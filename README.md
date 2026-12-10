# Discord Role Sync for Alliance Auth

This add-on keeps Alliance Auth's built-in Discord OAuth and lets admins choose which Auth groups and states grant existing Discord roles. It uses the guild and bot already configured for the built-in service.

## Install

This release supports **Alliance Auth 5.x**. Use the Python version required by your installed Alliance Auth release. Start with a working built-in Discord service. The add-on uses its existing guild configuration, bot credentials, and OAuth callback.

### Virtual environment

1. Activate the existing Auth virtual environment and change to the directory containing `manage.py`. Install the wheel from GitHub Releases.

   ```sh
   python -m pip install 'https://github.com/Redone0001/aa-discord-nextgen/releases/download/v0.6.0/aa_discord_nextgen-0.6.0-py3-none-any.whl'
   ```

2. Keep the built-in Discord app enabled and append the add-on in your Auth project's `settings/local.py`.

   ```python
   INSTALLED_APPS += ["aa_discord_nextgen"]
   ```

3. Run `python manage.py migrate` and restart the Auth web and Celery processes.
4. Run one persistent role worker under your process supervisor. Use the same user, virtual environment, working directory, and settings as your other Auth workers.

   ```sh
   python manage.py run_discord_role_sync
   ```

### Docker Compose

1. Use the Alliance Auth custom image build and add this line to `conf/requirements.txt`.

   ```text
   aa-discord-nextgen @ https://github.com/Redone0001/aa-discord-nextgen/releases/download/v0.6.0/aa_discord_nextgen-0.6.0-py3-none-any.whl
   ```

2. Append `INSTALLED_APPS += ["aa_discord_nextgen"]` in the mounted Auth settings file, typically `conf/local.py`.
3. Under `services` in the standard Alliance Auth Compose file, add a role worker using the same Auth base configuration. If your deployment uses a different anchor, use the one your Auth workers already share.

   ```yaml
   allianceauth_discord_roles:
     <<: *allianceauth-base
     entrypoint: ["auth", "run_discord_role_sync"]
   ```

4. Build the image, apply migrations in a one-off Auth container, then start the services.

   ```sh
   docker compose build
   docker compose run --rm --entrypoint auth allianceauth_gunicorn migrate
   docker compose up -d
   docker compose ps allianceauth_discord_roles
   ```

See the [Alliance Auth custom Docker image guide](https://allianceauth.readthedocs.io/en/latest/installation-containerized/docker.html#using-a-custom-docker-image) for the base image configuration.

### Role worker settings

The worker defaults to a 50-member window shared by mapping backfills and full reconciliation, a 0.1-second interval between work steps, and a one-second idle poll. Set `--window`, `--interval`, and `--poll` on the worker command to adjust these values. An upgrade from 0.1.0 uses the existing role mappings and linked accounts.

## Isolate remaining Discord Celery tasks

The role worker processes its backlog directly from the database. To isolate the built-in Discord tasks for account validation, nicknames, usernames, and explicit role requests, point the existing `discord.*` entry in your project's `celery.py` task routes to the dedicated queue.

```python
"discord.*": {"queue": "aa_discord"},
```

Run a Celery worker subscribed only to that queue. Replace `myauth` with your Auth project name.

```sh
celery -A myauth worker -Q aa_discord --concurrency=1 --prefetch-multiplier=1 -n discord@%h
```

For the standard Docker deployment, edit `conf/celery.py` and add this service under `services`.

```yaml
allianceauth_worker_discord:
  <<: *allianceauth-base
  entrypoint: ["celery", "-A", "myauth", "worker", "-Q", "aa_discord", "--concurrency=1", "--prefetch-multiplier=1", "-n", "worker_discord_%n"]
```

Keep the other workers subscribed to their existing general-purpose queues and exclude `aa_discord` from those workers. Alliance Auth's shared service validation tasks continue to run on their configured queues because they also update other services.

## Set up the roles

If you are moving from the built-in role sync, you can import existing roles from the configured Discord server. Run the preview and then the import from the directory containing `manage.py`.

```sh
python manage.py import_discord_role_mappings --dry-run
python manage.py import_discord_role_mappings
```

In Docker, use `auth import_discord_role_mappings` inside the Auth container. The import uses the built-in service's case-sensitive name matching, including its 100-character role-name limit. When an Auth group and a state share a matching role name, membership in either grants the role. The command keeps existing mappings and skips reserved names, Discord-managed roles, and duplicate Discord names. It reads Discord's role catalog once and saves mappings in Auth. After reviewing them, you can select mappings and run **Sync members of selected role mappings**.

1. In Django admin, open **Discord Role Sync → Discord roles** and add a mapping for each role Auth should manage. Paste the ID to use an existing role, or leave **Discord role ID** blank on a new mapping. Select the Auth groups and states that grant the role. Membership in **any** selected group or state grants it. The bot needs **Manage Roles**, and each mapped role must be below the bot's highest role.
2. Review existing Discord assignments before reconciling. Roles outside the mappings keep their current assignments, including any roles the built-in service granted before installation.
3. When you save a ready mapping in admin or the worker finishes creating its role, the add-on queues a sync for linked members of its selected groups and states. Adding a group or state to a ready mapping queues its members as well.

Use **Sync members of selected role mappings** to backfill existing or imported mappings on demand. **Reconcile all mapped roles for linked users** is available for guild-wide cleanup, such as applying a policy change to members who lost access when a source was removed from a mapping.

Grant mapping permissions only to admins trusted to control Discord access. If you want to revoke a mapped role from all linked members, clear its group and state selections and reconcile before deleting the mapping. Deleting a mapping releases that role from Auth management.

### Create a new Discord role

When you save a new mapping with a blank Discord role ID, the dedicated worker creates a role named after the mapping with zero guild permission bits. It then saves the new ID and schedules a sync for existing linked members of that mapping. **Role status** shows when it is ready or when Discord reports an error. For a failed creation, resolve the error and use **Retry failed Discord role creation**.

When upgrading an existing deployment to v0.4.0, run migrations and restart the dedicated role worker with the new release before saving a mapping with a blank ID.

## Backlog and priorities

- When Auth group membership or state changes, the add-on compares the member's mapped eligibility before and after the change. It queues a Discord update only if those roles differ. Losing one source of a role you still get from another source requires zero Discord role calls.
- Each linked member has at most one pending record. New changes are combined into that record and can raise its priority. Mapping backfills and full reconciliation use database cursors and stage work in bounded batches. Membership events can still mark additional users pending, so access removals are kept during a burst.
- The worker takes the highest-priority ready job from an available route. Access removals run first, then regular membership changes, mapping backfills, and full reconciliation. It rechecks current Auth eligibility and updates only the mapped roles that differ.
- Discord routes that share a bucket pause together. Independent routes stay eligible for work, and a global limit pauses all routes. The worker honors Discord's `Retry-After` in seconds and keeps the job's progress across a rate-limit pause.
- In **Discord Role Sync → Pending role syncs**, you can see effective priority, the next route, when it is ready, and any failure. The **Prioritize selected reconciliation work** action moves selected background work ahead of other reconciliations while access removals retain first priority. Network and server errors use bounded backoff with jitter. Permission errors surface immediately. After resolving a failure, reconcile the linked member or run full reconciliation again.
- Older Auth releases can contain a Discord account linked to multiple Auth users. The backlog reports that conflict as a failure. Resolve the duplicate links in Auth before reconciling those users.
- New and existing users still use the built-in Discord service page. Rejoining an existing Discord membership queues role updates on the role worker. Losing the `discord.access_discord` permission can still cause Alliance Auth to remove the user from the server.

The explicit Celery tasks `discord.update_groups`, `discord.update_groups_bulk`, and `discord.update_all_groups` use the same role mappings.

## Sync history

Open **Discord Role Sync → Sync history** in Django admin. A new mapped group membership change records the Auth user, group, affected role, and the time Auth saved the change. When the worker confirms a role write, the row shows when Discord confirmed it and the elapsed time. The history also shows when Discord already matched, another group or state kept the role, the user had no link, a later change superseded the work, or an error stopped the sync.

History recording starts after upgrading, applying migrations, and restarting Auth and the dedicated role worker. Staff can view it with the `aa_discord_nextgen.view_rolesynchistory` permission.

To remove the add-on, stop the role worker, remove the add-on from `INSTALLED_APPS`, and restart the Auth web and Celery processes. Alliance Auth will resume its default Discord group and state sync on subsequent updates.

## Run the tests

```sh
python -m django test --settings=tests.settings
```

The tests use SQLite and mock Discord at the client boundary.
