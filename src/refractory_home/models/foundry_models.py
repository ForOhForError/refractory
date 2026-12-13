import json
import logging
import os
import pathlib
import re
import secrets
import shutil
import string
import time
import typing
from datetime import timedelta
from enum import Enum

import bs4.element
import requests
import socketio
from bs4 import BeautifulSoup
from django.conf import settings
from django.core.validators import RegexValidator, validate_unicode_slug
from django.db import models, transaction
from django.db.models.signals import post_delete, post_save, pre_delete, pre_save
from django.contrib.auth.models import Group
from django.dispatch import receiver
from django.templatetags.static import static as static_url
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from websockets.sync.client import connect

from refractory_settings import SERVER_PORT
from web_interaction import foundry_interaction
from web_interaction.foundry_resource import INSTANCE_PATH
from web_server import RefractoryServer
from twisted.internet import reactor

import plyvel

DATA_PATH_BASE = "instance_data"
RELEASE_PATH_BASE = "foundry_releases"


class FoundryState(Enum):
    """
    Used to pass the current state of a foundry vtt instance.
    """

    INACTIVE = 0
    LICENSE = 1
    LICENSE_EULA = 2
    SETUP = 3
    JOIN = 4
    ACTIVE_UNKNOWN = 99


# Map redirect url to instance state
URL_TO_STATE = {
    "license": FoundryState.LICENSE_EULA,
    "setup": FoundryState.SETUP,
    "auth": FoundryState.SETUP,
    "join": FoundryState.JOIN,
}

# Search string to differentiate LICENSE and LICENSE_EULA states
LICENSE_STATE_SEARCH_STRING = 'form id="license-key"'  # scuffed but works

from web_interaction.template_rewrite import REWRITE_RULES


def generate_default_password() -> str:
    """Generates a random hex string as an internal password for foundry managed resources.

    :return: A random hex string to use as a password
    :rtype: str
    """
    return secrets.token_hex(32)


class FoundryInstance(models.Model):
    instance_name = models.CharField(max_length=30, unique=True)
    instance_slug = models.CharField(
        max_length=30, null=True, validators=[validate_unicode_slug], unique=True
    )
    display_name = models.CharField(max_length=256, null=True)
    admin_pass = models.CharField(max_length=256, default=generate_default_password)
    eula_accepted = models.BooleanField(default=False, blank=False, null=False)
    foundry_version = models.ForeignKey(
        "FoundryVersion",
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    # Group Permissions
    view_group = models.ForeignKey(
        Group,
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Group able to view the instance on the front page; when not set, any user can see the instance.",
    )
    access_group = models.ForeignKey(
        Group,
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Group able to log into and register users for the instance; when not set, any user can see the instance.",
    )
    gm_group = models.ForeignKey(
        Group,
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Group able to register GM users for the instance; when not set, only superusers can do so.",
    )
    manage_group = models.ForeignKey(
        Group,
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Group able to access the config page for the instance to install modules/systems and make worlds; when not set, only superusers can do so.",
    )

    def __str__(self) -> str:
        return self.display_name if self.display_name else self.instance_name

    def get_absolute_url(self):
        return reverse("instance_update", kwargs={"instance_slug": self.instance_slug})

    @classmethod
    def viewable_by_user(cls, user):
        if user:
            if user.is_superuser:
                return cls.objects.all()
            else:
                return cls.objects.filter(view_group=None) | cls.objects.filter(
                    view_group__in=user.groups.all()
                )
        else:
            return cls.objects.none()

    def user_can_view(self, user):
        if not user:
            return False
        elif user.is_superuser:
            return True
        elif user.is_authenticated:
            if self.view_group == None:
                return True
            else:
                return self.view_group in user.groups.all()
        else:
            return False

    def user_can_register(self, user):
        if not user:
            return False
        elif user.is_superuser:
            return True
        elif user.is_authenticated:
            if self.access_group == None:
                return True
            else:
                return self.access_group in user.groups.all()
        else:
            return False

    def user_can_register_gms(self, user):
        if not user:
            return False
        elif user.is_superuser:
            return True
        elif user.is_authenticated:
            if self.gm_group == None:
                return False
            else:
                return self.gm_group in user.groups.all()
        else:
            return False

    def user_can_manage(self, user):
        if not user:
            return False
        elif user.is_superuser:
            return True
        elif user.is_authenticated:
            if self.manage_group == None:
                return False
            else:
                return self.manage_group in user.groups.all()
        else:
            return False

    @classmethod
    def synch_to_refractory_hosting(cls):
        for instance in cls.objects.exclude(foundry_license=None):
            pass

    @property
    def data_path(self) -> str:
        return os.path.join(DATA_PATH_BASE, self.instance_slug)

    def make_instance_folder(self):
        os.makedirs(self.data_path, exist_ok=True)

    def delete_instance_folder(self):
        shutil.rmtree(self.data_path)

    @property
    def user_facing_base_url(self) -> str:
        url = f"/{INSTANCE_PATH}/{self.instance_slug}"
        return url

    @property
    def socketio_path(self) -> str:
        return f"{INSTANCE_PATH}/{self.instance_slug}/socket.io/"

    @property
    def server_facing_base_url(self) -> str:
        foundry_resource = RefractoryServer.get_server().get_foundry_resource(self)
        if foundry_resource:
            url = f"{foundry_resource.get_base_url()}/{INSTANCE_PATH}/{self.instance_slug}"
            return url
        return None

    def amend_invite_url(self, invite_url) -> str:
        foundry_resource = RefractoryServer.get_server().get_foundry_resource(self)
        if foundry_resource:
            replace_path = (
                f":{foundry_resource.port}/{INSTANCE_PATH}/{self.instance_slug}/"
            )
            return invite_url.replace(replace_path, f":{SERVER_PORT}/")
        return invite_url

    @property
    def instance_state(self) -> FoundryState:
        foundry_resource = RefractoryServer.get_server().get_foundry_resource(self)
        if foundry_resource:
            try:
                response = requests.get(self.server_facing_base_url)
            except requests.exceptions.ConnectionError:
                return FoundryState.INACTIVE
            if LICENSE_STATE_SEARCH_STRING in response.content.decode():
                return FoundryState.LICENSE
            else:
                url = response.url
                if len(url):
                    page = url.split("/")[-1]
                    return URL_TO_STATE.get(page, FoundryState.ACTIVE_UNKNOWN)
                else:
                    return FoundryState.ACTIVE_UNKNOWN
        else:
            return FoundryState.INACTIVE

    @property
    def instance_state_display(self) -> str:
        INACTIVE = 0
        LICENSE = 1
        LICENSE_EULA = 2
        SETUP = 3
        JOIN = 4
        ACTIVE_UNKNOWN = 99
        match self.instance_state:
            case FoundryState.INACTIVE:
                return "Offline"
            case FoundryState.LICENSE:
                return "License Check"
            case FoundryState.LICENSE_EULA:
                return "EULA Check"
            case FoundryState.SETUP:
                return "Instance Setup"
            case FoundryState.JOIN:
                return "World Online"
            case _:
                return "Processing"

    @property
    def online_states(self):
        return (FoundryState.SETUP, FoundryState.JOIN)

    @property
    def processing_states(self):
        return (
            FoundryState.LICENSE,
            FoundryState.LICENSE_EULA,
            FoundryState.ACTIVE_UNKNOWN,
        )

    def sync_world(self, join_info=None):
        try:
            if not join_info:
                join_info = self.get_join_info()
            world_id = join_info.get("world", {}).get("id")

            gm = self.get_managed_gm(world_id=world_id)
            if not gm:
                if (
                    world_id
                    and not self.managedfoundryuser_set.filter(
                        world_id=world_id, managed_gm=True
                    ).exists()
                ):
                    gamemaster_candidate_user = join_info.get("users", [{}])[0]
                    if gamemaster_candidate_user.get("role") == 4:
                        user_id, user_name = (
                            gamemaster_candidate_user.get("_id"),
                            gamemaster_candidate_user.get("name"),
                        )
                        gm = self.register_managed_gm(world_id, user_id, user_name)
            if gm:
                with requests.Session() as session:
                    self.vtt_session_login(gm, session)
                    sio = self.open_socketio_connection(session=session)
                    if sio:
                        with sio:
                            player_info_command = (
                                "getPlayersData"
                                if self.version_tuple[0] > 8
                                else "getSetupData"
                            )
                            players_data = sio.call(player_info_command)
                            user_dict = {
                                user.get("_id"): user
                                for user in players_data.get("users", [])
                            }
                            for re_user in ManagedFoundryUser.objects.filter(
                                managed_gm=False, instance=self, world_id=world_id
                            ):
                                vtt_user = user_dict.get(re_user.user_id)
                                if re_user.user_id and vtt_user:
                                    vtt_user_name = vtt_user.get("name")
                                    if vtt_user_name:
                                        re_user.user_name = vtt_user_name
                                        re_user.save()
                                else:
                                    event, data = re_user.get_create_message()
                                    try:
                                        user_response = sio.call(
                                            event, data=data, timeout=1
                                        )
                                    except TimeoutError:
                                        logging.warning(
                                            "Call to create user timed out. What happened?"
                                        )
                                        user_response = {}
                                        continue
                                    if user_response:
                                        call_result_array = user_response.get(
                                            "result", [None]
                                        )
                                        if len(call_result_array) == 0:
                                            call_result_array = [None]
                                        result = call_result_array[0]
                                        if result:
                                            vtt_user_id = result.get("_id")
                                            re_user.user_id = vtt_user_id
                                            re_user.save()
                                        else:
                                            logging.warning(
                                                f"User creation failed for user {re_user.user_name}"
                                            )
        except Exception as ex:
            logging.exception("sync failed")

    def register_managed_gm(self, world_id, user_id, user_name) -> "ManagedFoundryUser":
        managed_gm = ManagedFoundryUser(
            instance=self,
            world_id=world_id,
            user_id=user_id,
            user_name=user_name,
            managed_gm=True,
            user_password="",
            owner=None,
        ).save()
        return managed_gm

    def get_managed_gm(self, world_id=None) -> "ManagedFoundryUser | None":
        if not world_id:
            world_id = self.active_world_id
        if world_id:
            managed_gms = ManagedFoundryUser.objects.filter(
                managed_gm=True, instance=self, world_id=world_id
            )
            if len(managed_gms):
                return managed_gms.first()
        return None

    def pre_activate(self, port) -> bool:
        foundry_interaction.ensure_version_extracted(self.foundry_version)
        self.inject_config(port=port, clear_admin_pass=True)
        self.clear_unmatched_license()
        return self.assign_license_if_able()

    def post_activate(self):
        if self.wait_for_ready():
            self.activate_license()
            self.accept_eula_if_able()
            return True
        else:
            return False

    @property
    def is_active(self) -> bool:
        return (
            self.instance_name
            in RefractoryServer.get_server().get_active_instance_names()
        )

    def inject_config(self, port=30000, clear_admin_pass=False):
        config_path = os.path.join(self.data_path, "Config")
        os.makedirs(config_path, exist_ok=True)
        config_file_path = os.path.join(config_path, "options.json")
        if os.path.exists(config_file_path):
            with open(config_file_path) as config_file:
                config_obj = json.load(config_file)
        else:
            config_obj = {}
        config_obj.update(
            {"port": port, "routePrefix": INSTANCE_PATH + "/" + self.instance_slug}
        )
        if clear_admin_pass:
            admin_file_path = os.path.join(config_path, "admin.txt")
            if os.path.exists(admin_file_path):
                os.remove(admin_file_path)

        with open(config_file_path, "w") as config_file:
            config_file.write(json.dumps(config_obj))

    def deactivate_world(self) -> bool:
        if self.instance_state == FoundryState.JOIN:
            join_url = f"{self.server_facing_base_url}/join"
            response = requests.post(
                join_url,
                data={
                    "adminPassword": self.admin_pass,
                    "adminKey": self.admin_pass,
                    "action": "shutdown",
                },
            )
            if response.ok:
                return True
            else:
                return False
        else:
            return True

    def queue_world_activate(self, world_id):
        task_id = RefractoryServer.get_server().queue_and_dispatch(
            self.activate_world, world_id
        )
        return task_id

    def queue_instance_activate(self):
        task_id = RefractoryServer.get_server().queue_and_dispatch(self.activate)
        return task_id

    def activate_world(self, world_id, force=False) -> bool:
        # Try to activate if we're not already activated
        if not self.is_active:
            activated = self.activate()
            if not activated:
                return False

        # preamble to deactivate an activated world
        if self.instance_state == FoundryState.JOIN:
            if self.active_world_id != world_id:
                if force or not self.has_active_players():
                    self.deactivate_world()
                    tries = 0
                    while tries < 10 and self.instance_state != FoundryState.SETUP:
                        time.sleep(0.2)
                        tries += 1
                else:
                    return False
        # actually launch the new world
        if self.instance_state == FoundryState.SETUP:
            with requests.Session() as session:
                self.admin_session_login(session)
                activate_url = f"{self.server_facing_base_url}/setup"
                payload = {"world": world_id, "action": "launchWorld"}
                resp = session.post(activate_url, data=payload)
                if resp.ok:
                    return True
        return False

    def clear_unmatched_license(self):
        config_path = os.path.join(self.data_path, "Config")
        license_file_path = os.path.join(config_path, "license.json")
        if os.path.exists(license_file_path):
            with open(license_file_path) as license_file:
                license_obj = json.load(license_file)
        else:
            license_obj = {}
        license_string = None
        try:
            license_string = self.foundry_license.license_key.replace("-", "")
        except FoundryLicense.DoesNotExist:
            pass
        if license_obj.get("license", None) != license_string:
            if os.path.exists(license_file_path):
                os.remove(license_file_path)

    def accept_eula_if_able(self) -> bool:
        if self.instance_state == FoundryState.LICENSE_EULA:
            if self.eula_accepted:
                with requests.Session() as session:
                    eula_url = f"{self.server_facing_base_url}/license"
                    session.get(eula_url)
                    form_body = {
                        "accept": "on",
                    }
                    eula_res = session.post(eula_url, data=form_body)
                    if eula_res.ok:
                        logging.info(
                            "Accepting EULA automatically, as it has been manually agreed to."
                        )
                        return True
            else:
                logging.warning(
                    "Cannot accept EULA automatically, must be manually agreed to by user interaction at least once."
                )
        return False

    def assign_license_if_able(self) -> bool:
        try:
            if self.foundry_license:
                return True
        except FoundryLicense.DoesNotExist:
            available_license, to_shutdown = FoundryLicense.find_free_if_available()
            if available_license:
                if to_shutdown:
                    RefractoryServer.get_server().remove_foundry_instance(to_shutdown)
                available_license.instance = self
                available_license.save()
                return True
        return False

    @property
    def worlds(self) -> typing.List[dict]:
        active_world_id = self.active_world_id
        worlds_path = os.path.join(self.data_path, "Data", "worlds")
        all_worlds = []
        if os.path.exists(worlds_path) and os.path.isdir(worlds_path):
            for file_handle in os.listdir(worlds_path):
                world_path = os.path.join(worlds_path, file_handle)
                is_active_world = str(file_handle) == active_world_id
                if os.path.isdir(world_path):
                    world_json_path = os.path.join(world_path, "world.json")
                    if os.path.exists(world_json_path) and os.path.isfile(
                        world_json_path
                    ):
                        with open(world_json_path) as world_json:
                            world_dict = json.load(world_json)
                            world_dict["active"] = is_active_world
                            if not world_dict.get("id"):
                                world_dict["id"] = str(file_handle)
                            all_worlds.append(world_dict)
        return all_worlds

    def get_level_db(self, world_id, database_name):
        worlds_path = os.path.join(self.data_path, "Data", "worlds")
        if os.path.exists(worlds_path) and os.path.isdir(worlds_path):
            db_path = os.path.join(worlds_path, world_id, "data", database_name)
            if os.path.exists(db_path):
                return plyvel.DB(db_path)
        return None

    def get_nedb(self, world_id, database_name):
        worlds_path = os.path.join(self.data_path, "Data", "worlds")
        if os.path.exists(worlds_path) and os.path.isdir(worlds_path):
            db_path = os.path.join(worlds_path, world_id, "data", f"{database_name}.db")
            if os.path.exists(db_path):
                return pathlib.Path(db_path)
        return None

    def inject_managed_gm_to_db(self, world_id):
        # user ids must be 16-character alphanumeric
        id = "RefractoryAdmin0"
        user_data = {
            "name": "Refractory Managed GM",
            # GM role
            "role": 4,
            "_id": id,
            # Some password/salt pair for a blank password
            "password": "0fefa5a03ff8c87a8a9c334575382acfc5a6ee7ac5cbcf4538775bee7b7ea2d8754ba49a58e15ff63867e2de6cb2c5904aa1a1e842de5a2934609d729b4a7598",
            "passwordSalt": "68aec1c9c2259e177fb5b628fa94578bad9f30be29c6ad971a5d029476fbbee3",
            "avatar": None,
            "character": None,
            "color": "#ff0000",
            "pronouns": "",
            "hotbar": {},
            "permissions": {},
            "flags": {},
            "_stats": {},
        }
        if self.version_tuple[0] < 11:
            try:
                db = self.get_nedb(world_id, "users")
                if db:
                    lines = db.read_text().split("\n")
                    lines.append(json.dumps(user_data))
                    db.write_text("\n".join(lines))
                    return True
            except Exception:
                pass
        else:
            key, value = (
                f"!users!{id}".encode("ascii"),
                json.dumps(user_data).encode("ascii"),
            )
            try:
                db = self.get_level_db(world_id, "users")
                if db:
                    with db:
                        db.put(key, value)
                return True
            except Exception:
                pass
        return False

    def activate(self) -> bool:
        return RefractoryServer.get_server().add_foundry_instance(self)

    def deactivate(self):
        RefractoryServer.get_server().remove_foundry_instance(self)

    @classmethod
    def active_instances(cls) -> "cls":
        return cls.objects.filter(
            instance_name__in=RefractoryServer.get_server().get_active_instance_names()
        )

    def vtt_login(self, foundry_user) -> typing.Tuple[str | None, dict | None]:
        with requests.Session() as session:
            return self.vtt_session_login(foundry_user, session)

    def vtt_session_login(self, foundry_user, session):
        login_url = f"{self.server_facing_base_url}/join"
        session.get(login_url)
        form_body = {
            "userid": foundry_user.user_id,
            "password": foundry_user.user_password,
            "adminPassword": "",
            "action": "join",
        }
        login_res = session.post(login_url, data=form_body)
        if login_res.ok:
            return login_res.json().get("redirect"), dict(session.cookies)
        else:
            return None, None

    def admin_login(self) -> typing.Tuple[str | None, dict | None]:
        with requests.Session() as session:
            return self.admin_session_login(session)

    def admin_session_login(self, session) -> typing.Tuple[str | None, dict | None]:
        login_url = (
            f"{self.server_facing_base_url}/auth"
            if self.version_tuple[0] > 8
            else f"{self.server_facing_base_url}/setup"
        )
        session.get(login_url)
        admin_pass = self.admin_pass
        form_body = {
            "adminPassword": admin_pass,
            "adminKey": admin_pass,
            "action": "adminAuth",
        }
        login_res = session.post(login_url, data=form_body)
        return self.user_facing_base_url, dict(session.cookies)

    def wait_for_ready(self):
        MAX_ATTEMPTS = 5
        with requests.Session() as session:
            for attempt_no in range(MAX_ATTEMPTS):
                try:
                    base_url = f"{self.server_facing_base_url}/"
                    logging.info(f"attempting connection to {base_url}")
                    res = session.get(base_url)
                    return True
                except Exception as ex:
                    # logging.exception("couldn't connect")
                    if attempt_no < MAX_ATTEMPTS - 1:
                        logging.info("Time out - trying again")
                        time.sleep(1)
                    else:
                        logging.info("Total time-out.")
        return False

    def activate_license(self) -> bool:
        with requests.Session() as session:
            license_url = f"{self.server_facing_base_url}/license"
            session.get(license_url)
            try:
                if self.foundry_license:
                    form_body = {
                        "licenseKey": self.foundry_license.license_key,
                        "action": "enterKey",
                    }
                    license_res = session.post(license_url, data=form_body)
                    if license_res.ok:
                        try:
                            return True
                        except Exception:
                            return False
                    else:
                        return False
            except Exception:
                return False
        return False

    @property
    def active_player_range(self) -> range:
        return range(self.active_player_count)

    @property
    def active_player_count(self) -> int:
        join_info = self.get_join_info()
        return len(join_info.get("activeUsers", []))

    def has_active_players(self) -> bool:
        return self.active_player_count > 0

    @property
    def active_world_id(self) -> str:
        return self.get_join_info().get("world", {}).get("id")

    @property
    def active_world_name(self) -> str:
        return self.get_join_info().get("world", {}).get("title")

    @property
    def active_background_url(self) -> str:
        join_info = self.get_join_info()
        join_bg = join_info.get("world", {}).get("background")
        if not join_bg:
            join_bg_legacy = (
                join_info.get("world", {}).get("data", {}).get("background")
            )
            join_bg = join_bg_legacy
        if join_bg:
            return f"{self.user_facing_base_url}/{join_bg}"
        else:
            return static_url("refractory/img/ActiveWorld.png")

    @classmethod
    def inactive_url(cls):
        return static_url("refractory/img/InactiveWorld.png")

    @property
    def default_background_url(self) -> str:
        return FoundryInstance.inactive_url()

    @property
    def version_tuple(self) -> typing.Tuple:
        return self.foundry_version.version_tuple

    def get_join_info(self, sync=False) -> dict:
        if self.instance_state == FoundryState.JOIN:
            try:
                if self.version_tuple[0] > 8:
                    join_info = self.get_ws_response("getJoinData")
                else:
                    join_info = self.get_ws_response("getSetupData")
                if sync:
                    self.sync_world(join_info)
                if join_info:
                    return join_info
            except Exception as ex:
                pass
        return {}

    def open_socketio_connection(
        self, session=None, log_internals=False
    ) -> socketio.SimpleClient | None:
        base_url = self.server_facing_base_url
        login_url = f"{base_url}/join"
        if base_url:
            if not session:
                session = requests.Session()
            session_id = session.cookies.get("session", None)
            if not session_id:
                session.get(login_url)
                session_id = session.cookies.get("session", None)
            if session_id:
                connect_url = f"{base_url.replace('http', 'ws')}?session={session_id}"
                sio = socketio.SimpleClient(
                    logger=log_internals,
                    engineio_logger=log_internals,
                    http_session=session,
                )
                sio.connect(
                    connect_url,
                    socketio_path=self.socketio_path,
                    transports=["websocket"],
                )
                return sio
        return None

    def get_ws_response(
        self, initial_event_type, initial_event_data=None, session=None
    ) -> dict:
        sio = self.open_socketio_connection(session=session)
        if sio:
            with sio:
                if initial_event_data == None:
                    event = sio.call(initial_event_type)
                else:
                    event = sio.call(initial_event_type, data=initial_event_data)
                return event
        return {}

    def get_setup_info(self) -> dict:
        try:
            setup_info = self.get_ws_response("getSetupData")
            if setup_info:
                return setup_info
        except Exception as ex:
            pass
        return {}


class FoundryVersion(models.Model):
    class UpdateType(models.TextChoices):
        FULL = "Full", _("Full")
        UPDATE = "Update", _("Update")

    class UpdateCategory(models.TextChoices):
        PROTOTYPE = "Prototype", _("Prototype")
        DEVELOPMENT = "Development", _("Development")
        TESTING = "Testing", _("Testing")
        STABLE = "Stable", _("Stable")

    class DownloadStatus(models.TextChoices):
        NOT_DOWNLOADED = "Not Downloaded", _("Not Downloaded")
        DOWNLOADING = "Downloading", _("Downloading")
        DOWNLOADED = "Downloaded", _("Downloaded")

    version_string = models.CharField(max_length=30, unique=True)
    build = models.IntegerField(default=0)
    update_type = models.CharField(
        max_length=10, choices=UpdateType.choices, default=UpdateType.FULL
    )
    update_category = models.CharField(
        max_length=15, choices=UpdateCategory.choices, default=UpdateCategory.STABLE
    )
    download_status = models.CharField(
        max_length=15,
        choices=DownloadStatus.choices,
        default=DownloadStatus.NOT_DOWNLOADED,
    )

    @property
    def version_download_string(self):
        return f"{self.major_version}.{self.build}"

    @property
    def major_version(self):
        v_tuple = self.version_tuple
        return v_tuple[1] if v_tuple[0] == 0 else v_tuple[0]

    @property
    def version_tuple(self):
        return tuple([int(version) for version in self.version_string.split(".")])

    @property
    def node_app_root(self) -> str | None:
        electron_ver_path = os.path.join(
            RELEASE_PATH_BASE, self.version_string, "resources", "app"
        )
        node_ver_path = os.path.join(RELEASE_PATH_BASE, self.version_string)
        for candidate_path in [electron_ver_path, node_ver_path]:
            if os.path.exists(candidate_path):
                return candidate_path
        return None

    @property
    def executable_path(self) -> str:
        electron_ver_path = os.path.join(
            RELEASE_PATH_BASE, self.version_string, "resources", "app", "main.js"
        )
        node_ver_path = os.path.join(RELEASE_PATH_BASE, self.version_string, "main.js")
        for candidate_path in [electron_ver_path, node_ver_path]:
            if os.path.exists(candidate_path):
                return candidate_path
        else:
            return "false"

    @property
    def downloaded(self) -> bool:
        return self.download_status == FoundryVersion.DownloadStatus.DOWNLOADED

    def __str__(self) -> str:
        return self.version_string

    def download_version(self, foundry_session_id):
        foundry_interaction.download_single_release(self, foundry_session_id)

    @classmethod
    def download_from_timed_url(cls, timed_url):
        pass


# regular expression and validator for foundry licenses
FOUNDRY_LICENSE_REGEX = (
    "^[A-Z1-9]{4}-[A-Z1-9]{4}-[A-Z1-9]{4}-[A-Z1-9]{4}-[A-Z1-9]{4}-[A-Z1-9]{4}$"
)
foundry_license_validator = RegexValidator(
    FOUNDRY_LICENSE_REGEX,
    _("Foundry Licenses are of format XXXX-XXXX-XXXX-XXXX-XXXX-XXXX"),
)


class FoundryLicense(models.Model):
    license_key = models.CharField(
        max_length=29, validators=[foundry_license_validator], unique=True
    )
    license_name = models.CharField(max_length=255, default="")
    instance = models.OneToOneField(
        "FoundryInstance",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="foundry_license",
    )

    @classmethod
    def find_free_if_available(
        cls,
    ) -> "typing.Tuple[FoundryLicense | None, FoundryInstance | None]":
        active_instance_names = (
            RefractoryServer.get_server().get_active_instance_names()
        )
        free_licenses = cls.objects.exclude(
            instance__instance_name__in=active_instance_names
        )
        if free_licenses.exists():
            return free_licenses.first(), None
        else:
            available_instances = []
            for instance_name in active_instance_names:
                try:
                    instance = FoundryInstance.objects.get(instance_name=instance_name)
                    if not instance.has_active_players():
                        return instance.foundry_license, instance
                except FoundryInstance.DoesNotExist:
                    pass
        return None, None

    @classmethod
    def load_from_foundry_account(cls, foundry_session, foundry_username):
        with requests.Session() as rsession:
            rsession.cookies.update({"sessionid": foundry_session})
            licenses = foundry_interaction.get_licenses(rsession, foundry_username)
            for license_ix, license_obj in enumerate(licenses):
                license_key = license_obj.get("license_key")
                license_name = license_obj.get("license_name", "").strip()
                if not license_name:
                    license_name = f"{foundry_username} License {license_ix + 1}"
                if not FoundryLicense.objects.filter(license_key=license_key).exists():
                    FoundryLicense(
                        license_key=license_key, license_name=license_name
                    ).save()

    def get_absolute_url(self):
        return reverse("license_update", kwargs={"id": self.id})


class FoundryRole(models.IntegerChoices):
    PLAYER = 1
    GM = 4


class ManagedFoundryUser(models.Model):
    user_name = models.CharField(max_length=255, default="")
    user_id = models.CharField(max_length=255, blank=True, default="")
    user_password = models.CharField(max_length=64, default=generate_default_password)
    world_id = models.CharField(max_length=255, default="")
    instance = models.ForeignKey(FoundryInstance, on_delete=models.CASCADE)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL
    )
    managed_gm = models.BooleanField(default=False)
    initial_role = models.IntegerField(choices=FoundryRole, default=FoundryRole.PLAYER)

    def get_create_message(self) -> typing.Tuple[str, dict]:
        message_data = {"type": "User", "action": "create"}
        create_data = {
            "name": self.user_name,
            "role": self.initial_role,
        }
        mojor_version = (
            self.instance.foundry_version.major_version
            if self.instance.foundry_version
            else 0
        )
        if mojor_version > 7:
            create_data.update(
                {
                    "_id": None,
                    "password": self.user_password,
                    "avatar": None,
                    "character": None,
                    "color": "#bf28cc",
                    "pronouns": "",
                    "hotbar": {},
                    "permissions": {},
                    "flags": {},
                }
            )
        else:
            # Needs testing
            create_data.update({"accessKey": self.user_password})
        data_list = [create_data]

        # TODO: Change password for very old versions
        if mojor_version > 11:
            create_operation = {
                "data": data_list,
                "options": {"temporary": False, "renderSheet": False, "render": True},
                "parent": None,
                "modifiedTime": int(time.time()),
                "render": True,
                "renderSheet": False,
            }
            message_data["operation"] = create_operation
        else:
            message_data["data"] = data_list
        return "modifyDocument", message_data


INVITE_CODE_CHARS = string.ascii_letters + string.digits


def generate_random_slug(length=20) -> str:
    return "".join([secrets.choice(INVITE_CODE_CHARS) for _ in range(length)])


class FoundryInvite(models.Model):
    invite_name = models.CharField(max_length=255, default="Invite")
    invite_code = models.CharField(
        max_length=64,
        null=False,
        default=generate_random_slug,
        validators=[validate_unicode_slug],
        unique=True,
    )
    uses = models.PositiveSmallIntegerField(
        default=1,
        null=False,
        help_text="Number of uses this invite has remaining. Set to 0 for infinite uses.",
    )
    assign_user_groups = models.ManyToManyField(
        Group,
        blank=True,
        help_text="Groups that will be assigned to users generated from this invite",
    )

    def use_invite(self):
        if self.uses != 0:
            self.uses -= 1
            if self.uses == 0:
                self.delete()
