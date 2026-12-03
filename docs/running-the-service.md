# Running the service

What the deployment is made of, what it does on its own, and what needs a person. If you are
looking up a marker or an exit code from a log, go straight to the
[Operator reference](operator-reference.md).

---

## The shape of it

Three small services around two shared volumes.

**syncer** runs `validate`, then `sync`, then `build`, on a loop - every six hours by default.
It writes into the volumes. It reads manifests from one of three places, set in
`deploy/docker-compose.yml`: the copy baked into its image, a bind-mounted checkout, or a
`git clone` of `REPO_URL`.

**web** (nginx) serves the volumes on `:8080` over plain HTTP, behind whatever terminates TLS.
On first boot it seeds an empty volume from a snapshot baked into the image, so the site works
before the syncer's first cycle. It watches the generated routes file and reloads within
`RELOAD_POLL` seconds (60 by default) of it changing.

nginx runs as PID 1 via `exec`, so if it dies the container exits and `restart: unless-stopped`
brings it back. It also handles its own signals, and the base image's `STOPSIGNAL SIGQUIT`
means `docker compose stop` drains connections rather than timing out and being killed. Run as
a background daemon under a shell loop, as this once was, a dead server left a container Docker
considered healthy while nothing was being served - restart policies react to exit codes, not
to what is listening.

**cloudflared** (opt-in) provides ingress through a Cloudflare Tunnel: no inbound ports, TLS at
the edge. Alternatively point OPF's own reverse proxy at the internal `web:8080`; see
`deploy/reverse-proxy.example.conf`.

## Ingress modes

```bash
# Local testing, publishes 127.0.0.1:8080
docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.local.yml up -d --build

# Cloudflare Tunnel; set CLOUDFLARE_TUNNEL_TOKEN in deploy/.env first
docker compose --profile tunnel up -d --build
```

`deploy/.env.example` lists every variable. Copy it to `deploy/.env` before the first run.

## What updates on its own

**Content.** New or re-synced files, re-rendered pages and an updated `catalog.json` are served
as soon as the syncer writes them. nginx needs no reload for content.

**Routes, within about a minute.** A brand-new standard, a new major line, a new rules revision
or a new `410` are *routing* changes, and nginx picks those up on reload. The web container
watches the generated routes file and reloads shortly after the syncer writes it. A routes file
that fails `nginx -t` is not loaded: the previous config keeps serving, `ROUTES REJECTED` is
logged, and it is retried on the next poll once corrected. If the web container *starts* with
such a file (a restart, or a redeploy), it keeps a copy as `cairn-routes.conf.rejected` and
starts on the routes baked into its image instead of refusing to start.

**Frozen bytes, every 24 hours.** Once `VERIFY_INTERVAL` has passed since the last verify pass
that ran to the end, the cycle runs `cairn sync --verify` instead of a plain sync. This
re-fetches frozen artifacts and compares them against the recorded SHA-256, because an ordinary
sync skips them entirely and would never notice an upstream re-tag.

The time of that pass is kept in a stamp, `.cairn-last-verify`, beside the routes file, and it
survives restarts on purpose: a restart or a redeploy runs a plain sync unless a verify is
already due, rather than re-downloading every frozen artifact after each crash. The first cycle
on a fresh routes volume has no stamp, so it verifies; so does one whose stamp is in the future,
after the clock has stepped back. To force a verify, delete the stamp and restart the syncer,
from `deploy/`:

```bash
docker compose exec syncer rm /data/conf/.cairn-last-verify
docker compose restart syncer
```

**Drifted files.** Once a sync has fetched an artifact and found upstream still agrees with the
record, it hashes the served copy too and rewrites it if that has drifted. For a draft that
happens every cycle; for a frozen publication, on the verify pass. So the detection window for
the frozen corpus is `VERIFY_INTERVAL` (24h), not `SYNC_INTERVAL` (6h).

## What does not update on its own

**A genuinely new standard, in the default image-baked mode.** The syncer only knows the
manifests baked into its image, so a new standard needs a new image via the publish workflow
and a redeploy. In git-pull or bind-mount mode it is picked up automatically.

**Anything in `deploy/nginx.conf`.** That file ships inside the web image. A change to the
cache map or the base config needs an image rebuild and a redeploy, not merely a scheduled
sync. The generated routes file is the part that updates by itself; the static config is not.

**Anything in `src/cairn/`.** Same reasoning: it is the syncer image.

## Running cairn by hand on a live volume

`cairn sync` and `cairn build` take an exclusive lock on the document root (a `.cairn-lock`
file there, which nginx never serves). A manual run started while the loop is mid-step prints
`Waiting for another cairn run to finish` and carries on when the loop's step ends; the loop
waits for a manual run the same way. `cairn sync --dry-run` writes nothing and takes no lock.

## The syncer runs unprivileged

The syncer container runs as `cairn`, uid and gid 10001, never as root. It is the part that
fetches and parses whatever upstream serves, so that is where a bug should find the least.

Fresh volumes need nothing: both images own their mount points as 10001, and Docker gives a new
volume the ownership of the directory it is first mounted over, whichever container that is.
The web image's seed snapshot is owned the same way.

Two cases need one command, run once:

- **Volumes written before 0.3.0**, when the syncer ran as root. From `deploy/`, before or
  after starting the new syncer (it logs `VOLUME NOT WRITABLE` and skips cycles until then):

  ```bash
  docker compose run --rm --no-deps --user 0 --cap-add CHOWN --entrypoint chown syncer -R 10001:10001 /data/site /data/conf
  ```

  Add the `repo_data` mount point (`/repo`) to the list in git-pull mode. `--cap-add CHOWN` is
  needed because the service drops every capability (see below), and without it even root
  cannot change an owner.
- **A host directory bind-mounted in place of a volume**: `chown -R 10001:10001` it on the host.

A bind-mounted manifests checkout only has to be readable by uid 10001; it is never written.

`docker compose exec syncer cairn ...` runs as the same user, so a manual run cannot leave
files the loop is unable to replace.

## What the containers may do

Every service runs with `no-new-privileges` and drops every Linux capability, and web and
syncer run on a read-only image. `deploy/docker-compose.yml` says why each setting is safe.

- **syncer** needs no capability and writes only to its volumes. In git-pull mode the
  `repo_data` volume is therefore required: the clone has nowhere else to go, and every cycle
  fails until it is mounted.
- **web** gets back the five capabilities its root entrypoint and nginx's master use, and keeps
  nginx's pid file and temp directories in memory.
- **cloudflared** needs no capability either. Its image stays writable, because nothing has yet
  shown that a connected tunnel writes nothing.

`docker compose run` inherits all of this, which is why the chown above adds back the one
capability it needs.

## Docker version

Docker Engine 20.10.10 or later. The images are Debian 13 and Alpine based, and earlier engines'
default seccomp profile refuses system calls their C libraries use (`clone3`, `faccessat2`): the
syncer cannot start threads, and image builds on that host fail in `apt-get`. On an older engine,
build the images elsewhere and give only the syncer `security_opt: [seccomp:unconfined]` in a
`docker-compose.override.yml`, until the engine can be upgraded. Compose appends an override's
`security_opt` to the base file's rather than replacing it, so `no-new-privileges` stays on;
`docker compose config` shows both.

## A `GITHUB_TOKEN` is optional but recommended

Public `raw.githubusercontent.com` fetches need no authentication, but the GitHub API calls do
- release-asset lookups, and the best-effort commit pinning that turns a tag into a permanent
SHA in the provenance record - and all GitHub requests share a rate limit. Setting
`GITHUB_TOKEN` (or `GH_TOKEN`) lifts that limit. CI and the syncer both pass it through.

The token you supply - in `deploy/.env`, or as the `github_token` secret to an image build -
must be a **fine-grained personal access token whose repository access is "Public
repositories"**, which makes it read-only and grants nothing else. Not a classic token, and not
any token that can read a private repository. It is sent for every repository a manifest names,
and a manifest is one pull request away: with a token that can read private repositories, a
manifest naming one has the syncer fetch its files with those credentials and publish them on
the site, where published bytes are write-once. CI needs nothing from you here: it uses the
workflow's own token, which is scoped to this repository, and this repository is public.

The token goes to `api.github.com` and `raw.githubusercontent.com` over https, and nowhere
else. A request that starts at any other host never carries it, even if it is redirected onto
GitHub, and a redirect from GitHub to another host drops it. A `from: url` artifact is
therefore always fetched without credentials, so it has to be public.

Without it, nothing breaks: the commit pinning is best-effort and a sync that cannot reach the
API still succeeds, recording the ref without a commit. But frequent or high-volume syncs can
be throttled, and the provenance is less complete than it could be.

## Upstreams must be on the public internet

The syncer fetches whatever a manifest names and publishes what comes back, from its own
position on the network. So it refuses any response, on any redirect hop, from an address that
is not public: loopback, the private ranges, link-local (including the cloud metadata endpoint
at 169.254.169.254), IPv6 unique local, and the rest. It judges the address the connection
actually reached, so DNS cannot point a public-looking name inward.

The cost is that an upstream on the deployment's own network, an internal mirror for example,
cannot be a source. Such a fetch fails as `fetch failed [NonPublicAddress: ...]` and is not
retried.

## When a cycle fails

A failure is reported per standard, not per run. `cairn sync` replicates every standard it can,
records the ones that failed, and exits non-zero. The loop still runs `cairn build`, so one
broken upstream does not stop the rest of the registry reaching the site.

The same holds one level down: a publication that fails does not abandon the others belonging
to its standard. That matters most on a verify pass, where the point of the run is to have
*read* every published artifact. Abandoning the rest after one failure while still exiting with
a code meaning "ran to the end" had the loop stamp a verification of bytes it never looked at,
suppressing the next attempt for a full interval.

Failures within one standard are collected and reported together, so it counts as one failed
standard however many of its publications were involved.

The exit codes and every marker are in the [Operator reference](operator-reference.md).

## Backups, and what they are for

The volume is the published record. Two of the failure modes in the operator reference -
`PROVENANCE UNREADABLE` and `UNVERIFIABLE PUBLISHED FILE` - are resolved by comparing the bytes
on the volume against an independent copy. If you have no independent copy, they are resolved
by deciding, without evidence, what was published.

Keep one.
