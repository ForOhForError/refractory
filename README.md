# Refractory

Managed FoundryVTT instances for self-hosted setups, including an alternate auth system.

Meant to be run as a container; running the server outside of a container for non-development purposes is discouraged and won't be supported.

## Notes on Release Status

The current version of refractory is still in its alpha phase. While much of the core functionality exists, the server administrator still
needs to be involved heavily for use of the server, and interaction with the default django admin panel is necessary for some operations.

The current UI also focuses on barebones functionality over niceties, and is likely to change.

Until the container images are published to a registry, migrations will be squashed into an initial migration file.

## Notes on Foundry Licenses

Foundry licensing requires that only a single instance is available for use by players under a single license key.

Refractory will keep this requirement fulfilled by assoicating each running instance with a license key. These keys
are stored in the application's database.

When an instance is launched, it will attempt to associate a license key in the application's database with that instance.
Any key not currently in use by an instance will be valid for movement between instances.
Additionally, any key in use by an instance with no active players on it will be considered valid for movement between instances,
though that instance will be automatically shut down before the license is moved.

## Deploying

The supported method for deploying Refractory is via Docker Compose. A sample config is given below:

```yml
version: '3.5'
services:
  refractory:
    image: ghcr.io/forohforerror/refractory:latest
    container_name: refractory
    restart: 'unless-stopped'
    environment:
      # Where your instance will be hosted, as a comma seperated list.
      # Note that DJANGO_CSRF_TRUSTED_ORIGINS should be set with the protocol string included
      - DJANGO_ALLOWED_HOSTS=example.com
      - DJANGO_CSRF_TRUSTED_ORIGINS=https://example.com
      # Uncomment the below line and set the secret key randomly. Don't use online generators, as it's bad security practice. If unset, the key will be set randomly. This would expire all sessions every server restart.
      # - DJANGO_SECRET=MY_SECRET_HERE_PLEASE_GENERATE_THIS_SECURELY
    volumes:
      # Store zipped foundry release artifacts
      - foundry_releases_zip:/home/refractory/foundry_releases_zip
      # The foundry_releases volume mount can be removed, but releases will have to be unzipped the first time they're launched
      # on a new container
      - foundry_releases:/home/refractory/foundry_releases
      # Where your instance data is actually stored
      - instance_data:/home/refractory/instance_data
      # Where sqlite database is stored
      - db:/home/refractory/db
      # Stores a file responsible for keeping track of if the server needs to apply migrations from version to version
      - update-data:/home/refractory/refractory_data
volumes:
  update-data:
  foundry_releases_zip:
  foundry_releases:
  instance_data:
  db:
```

Note: It is recommended to deploy Refractory behind a reverse proxy, and to apply TLS for secure operation; doing so is left as an exercise to the reader.

## How it works

Refractory acts as a reverse proxy, routing requests to the correct server instance, each of which is running as a nodejs subprocess within the refractory container.

It also intercepts traffic to and from the Foundry instances, to inject its login button on the Foundry instance login page, and to log users in to the Foundry instances.

## To-do

Initial Release:

- [X] Core Reverse Proxy and Login Management
- [X] License Management and Corresponding Pages
- [X] Version/Release Management and Corresponding Pages
- [X] Instance Management and Corresponding Pages
- [X] Invite Management and Corresponding Pages
- [X] Player/GM Registration
- [X] Group Management
- [X] Instance Configuration Button
- [ ] Basic User and Player Management (delete/disable/password reset without admin panel?)
- [x] Env vars for setting up an initial admin account
- [X] Action for releasing container images to a registry
- [x] Validate basic setup for reasonable major version range
  - [ ] 8: needs additional work to get the system installer to behave, but functions when bypassed
  - [x] 9
  - [x] 10
  - [x] 11
  - [x] 12
  - [x] 13
  - [x] 14

Nice-to-haves:

- [ ] Support for major versions 8 and lower
- [ ] Better UI/UX
- [ ] Standard User Features - Password change, forgot password
- [ ] Barebones non-managed mode
- [ ] Download version from timed url
- [ ] In-depth desync protection (prevent user passwords from being changed, etc)
- [ ] Instance importing
- [ ] Cleanup of removed instances/versions
- [x] Smarter management of extracted foundry versions - zip file should be the authoritative artifact
- [ ] Discord auth as secondary or alternate login
- [ ] Internal error on sync until browser cache is cleared?
