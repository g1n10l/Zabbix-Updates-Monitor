# Zabbix Updates Monitor (zum)

**Monitor Linux package updates in Zabbix.** zum is a small service and a Zabbix template that show which servers have pending system updates, security updates or kernel updates, and which need a reboot. It works with APT on Debian and Ubuntu, and with DNF on RHEL, AlmaLinux and Rocky Linux.

## What it is for

Use zum if you look after several Linux servers and want Zabbix to alert you when one of them needs attention:

- **Security updates** are waiting to be installed.
- **Regular and kernel updates** are waiting, each counted separately.
- **A reboot is required**, for example after a kernel update.
- **Unused packages and old kernels** can be removed (`apt autoremove`, `dnf autoremove`).
- **The update check itself** has stopped working on a host.

Each host reports to the Zabbix server itself (trap mode, no Zabbix agent needed) or through the Zabbix agent. Checks are spread over time, so that many servers do not ask the repositories at the same moment.

In short, zum is for anyone looking for a way to:

- monitor Linux updates with Zabbix
- get a Zabbix alert for pending security updates
- check apt updates in Zabbix (Debian, Ubuntu)
- check dnf updates in Zabbix (RHEL, AlmaLinux, Rocky Linux)
- get a Zabbix trigger when a Linux server needs a reboot
- see the number of available package updates on every server
- find old kernels and unused packages on Linux servers
- monitor package updates without a Zabbix agent

Search terms: *zabbix linux updates*, *zabbix apt updates*, *zabbix dnf updates*, *zabbix security updates*, *zabbix pending updates*, *zabbix reboot required*, *zabbix kernel update*, *zabbix patch monitoring*, *zabbix debian updates template*, *zabbix ubuntu updates template*, *linux update monitoring*.

zum only reports. It never installs system updates or removes packages; the only package it can upgrade is zum itself.

- [What it is for](#what-it-is-for)
- [Requirements](#requirements)
- [Installation](#installation)
- [Quick start](#quick-start)
- [Communication modes](#communication-modes)
- [Commands](#commands)
- [Configuration](#configuration)
- [Zabbix templates](#zabbix-templates)
- [How checks work](#how-checks-work)
- [Upgrading zum](#upgrading-zum)
- [Files](#files)
- [Troubleshooting](#troubleshooting)
- [Uninstalling](#uninstalling)
- [Development](#development)

## Requirements

| | Debian family | Red Hat family |
|---|---|---|
| Package | `zum.deb` | `zum.rpm` |
| Systems | Debian, Ubuntu | RHEL, AlmaLinux, Rocky Linux |
| Package manager | APT | DNF 4 |
| Tested on | Debian 13 | AlmaLinux 10 (SELinux enforcing) |

- systemd and Python 3. The package manager installs the other dependencies.
- Zabbix 7.0 or newer for the templates. They have been used with Zabbix 8.0.

> **Status:** zum is in testing (0.1.0). Trap mode has been tested on the two systems above. Agent mode has not yet been tested on a real host.

Network connections:

| Direction | Port | When |
|---|---|---|
| Host → Zabbix server | TCP 10051 | Trap mode |
| Zabbix server → host | TCP 10050 | Agent mode |
| Host → GitHub | TCP 443 | Every 12, 24 or 48 hours (latest zum version) and when zum is upgraded |
| Host → `repo.zabbix.com` | TCP 443 | Only when zum installs the Zabbix agent |

zum does not change the firewall. Open these ports yourself where needed.

## Installation

Debian, Ubuntu:

```bash
wget https://github.com/g1n10l/Zabbix-Updates-Monitor/releases/latest/download/zum.deb
wget https://github.com/g1n10l/Zabbix-Updates-Monitor/releases/latest/download/SHA256SUMS
sha256sum --ignore-missing -c SHA256SUMS
sudo apt install ./zum.deb
```

RHEL, AlmaLinux, Rocky Linux:

```bash
curl -LO https://github.com/g1n10l/Zabbix-Updates-Monitor/releases/latest/download/zum.rpm
curl -LO https://github.com/g1n10l/Zabbix-Updates-Monitor/releases/latest/download/SHA256SUMS
sha256sum --ignore-missing -c SHA256SUMS
sudo dnf install ./zum.rpm
```

The packages are not GPG-signed; the checksum only confirms that the download matches the release.

The installation creates `/etc/zum/zum.conf`, then enables and starts `zum.service`. The initial mode depends on the host:

- **Zabbix agent found:** agent mode. zum adds its `Include` line to the agent configuration and restarts the agent. The agent's existing `Server` and `Hostname` stay as they are.
- **No agent:** trap mode, with no server address yet. Set one as shown below.

## Quick start

This sets up trap mode, which needs no Zabbix agent.

1. In Zabbix, import [`template/zum-trap.json`](template/zum-trap.json) (**Data collection → Templates → Import**).
2. Link the template to the host. The host name in Zabbix must match the name zum sends, by default the one in `/etc/hostname`.
3. On the host, set the mode and the server address:

   ```bash
   sudo zum set communication trap
   sudo zum set ip 192.0.2.10
   ```

4. Run a check and look at the result:

   ```bash
   sudo zum status
   ```

   The `Communication` line should say `last send OK`.

`sudo zum setup` offers the same settings as a full-screen form.

## Communication modes

| | Trap | Zabbix agent |
|---|---|---|
| Template | `zum-trap` | `zum-agent` |
| Who connects | The host, after every check | The Zabbix server, every 5 minutes |
| Agent on the host | Not needed | `zabbix-agent2` or `zabbix-agent` |
| Default port | 10051 | 10050 |

Link only one of the two templates to a host.

### Trap

zum sends its state with the Zabbix sender protocol; `zabbix_sender` is not needed. The template macro `{$ZUM.TRAPPER.HOSTS}` lists the addresses allowed to send data. By default it allows all, so you may want to narrow it. Do not leave it empty: that rejects every sender.

### Zabbix agent

```bash
sudo zum set ip 192.0.2.10
sudo zum set communication zabbix-agent
```

If no agent is installed, zum adds the newest official Zabbix repository, unless a `zabbix-release` package is already installed, and then installs `zabbix-agent2`. If that fails, it tries `zabbix-agent`.

> **Switching to agent mode changes the agent configuration.** zum overwrites `Server`, `ServerActive`, `Hostname` and `ListenPort` with its own settings and restarts the agent. The original file is kept once, next to it, with the suffix `.zum-backup`.

`zum set ip` accepts a single IPv4 address. If the agent must accept several addresses, for example all nodes of a Zabbix HA cluster, edit `Server` in the agent configuration afterwards and restart the agent. A later change of the address or the mode in zum overwrites it again.

## Commands

Commands that change something or run a check need root.

| Command | What it does |
|---|---|
| `zum setup` | Configuration form |
| `zum set communication zabbix-agent\|trap` | Choose the communication mode |
| `zum set hostname [NAME]` | Host name in Zabbix; without a name, follow `/etc/hostname` |
| `zum set ip ADDRESS` | IPv4 address of the Zabbix server |
| `zum set port [PORT]` | Port; without a number, the default of the mode |
| `zum set system update check 1h\|6h\|12h\|1d\|5d\|15d\|30d` | How often to check for system updates |
| `zum set update check 12h\|24h\|48h` | How often to look for a new zum |
| `zum enable auto-upgrade` | Install a new zum when it is found |
| `zum disable auto-upgrade` | Only look for it and report it to Zabbix |
| `zum status` | As root, run a check and show the result; otherwise show the last saved one |
| `zum status --cached` | Show the last saved result without a check |
| `zum check` | Run a check and, in trap mode, send the result |
| `zum test` | Send the last saved result again (trap mode) |
| `zum version` | Installed version and the latest one on GitHub |
| `zum upgrade` | Install the latest zum from GitHub |

`zum check` and `zum test` return exit code 1 on failure, so they can be used in scripts.

The checks run in a service:

```bash
systemctl status zum                # is it running, latest log lines
sudo systemctl stop zum             # stop the checks
sudo systemctl disable --now zum    # stop them and do not start at boot
sudo journalctl -u zum              # full log
```

Upgrading zum does not start a service that you stopped or disabled.

## Configuration

Settings are stored in `/etc/zum/zum.conf`. Package upgrades keep this file.

| Key | Command | Meaning | Values | Default |
|---|---|---|---|---|
| `communication` | `zum set communication` | Communication mode | `agent`, `trap` | `trap`, or `agent` if an agent was found at installation |
| `hostname` | `zum set hostname` | Host name in Zabbix | Name | Empty: the name in `/etc/hostname` |
| `server` | `zum set ip` | Zabbix server | IPv4 address | Empty, or taken from the agent found at installation |
| `port` | `zum set port` | Port | 1–65535 | Empty: 10050 (agent) or 10051 (trap) |
| `interval` | `zum set system update check` | How often to check for system updates | `1h`, `6h`, `12h`, `1d`, `5d`, `15d`, `30d` | `1d` |
| `update_check` | `zum set update check` | How often to look for a new version of zum | `12h`, `24h`, `48h` | `12h` |
| `auto_upgrade` | `zum enable auto-upgrade`, `zum disable auto-upgrade` | Install a new version of zum when it is found | `yes`, `no` | `no` |

Prefer `zum set` or `zum setup` to editing the file. The service notices a direct edit within about 15 seconds, but only the commands also update the Zabbix agent.

## Zabbix templates

The templates are in [`template/`](template) and on every host in `/usr/share/zum/`. Both have the same items and triggers.

### Triggers

| Problem | Severity | When |
|---|---|---|
| `Regular updates to install N` | Information | Regular updates are waiting |
| `Security updates to install N` | Warning | Security updates are waiting |
| `Kernel updates to install N` | Average | Kernel packages are waiting |
| `Reboot required` | High | The system asks for a reboot, or a newer kernel is installed than the one running |
| `Unused packages to remove N` | Information | `apt autoremove` or `dnf autoremove` would remove packages |
| `Old kernel versions to remove N` | Information | The same, for old kernels. `N` counts versions, not packages |
| `Upgrade zum to X` | Warning | zum on the host is older than the template |
| `Upgrade zum template to X` | Warning | The template is older than zum on the host |
| `No updates check for longer than the interval + 24h` | Warning | The last successful check is too old |

`N` is the total number waiting in that group. Each group has at most one open problem per host. When the number changes, the old problem closes and, within about a minute, a new one opens with the new total. For example, if 2 regular updates are waiting and 3 more arrive, `Regular updates to install 2` is replaced by `Regular updates to install 5`. The age of the problem therefore starts again at every change, and each change can send notifications if your Zabbix actions are set up for these problems.

### Items

The master item `zum.raw` receives the whole state as JSON; the other items are extracted from it.

| Key | Content |
|---|---|
| `zum.regular`, `zum.security`, `zum.kernel` | Number of waiting packages |
| `zum.autoremove` | Number of unused packages to remove |
| `zum.old_kernels` | Number of old kernel versions to remove |
| `zum.reboot` | 0 no, 1 required, 2 unknown |
| `zum.reboot.reason` | Why a reboot is needed |
| `zum.checked_at` | Time of the last successful check |
| `zum.interval` | Configured interval in seconds |
| `zum.valid`, `zum.error` | Whether the last check succeeded, and the error if not |
| `zum.version`, `zum.version.code` | zum version on the host |
| `zum.github.version` | Latest zum version on GitHub |

### Macros

| Macro | Default | Meaning |
|---|---|---|
| `{$ZUM.CHECK.GRACE}` | `86400` | Seconds allowed beyond the interval before the missing-check problem |
| `{$ZUM.TRAPPER.HOSTS}` | `0.0.0.0/0,::/0` | Addresses allowed to send data (`zum-trap` only) |
| `{$ZUM.VERSION}`, `{$ZUM.VERSION.CODE}` | Template version | Compared with the version on the host; do not change |

## How checks work

`zum.service` runs two kinds of checks:

- **Full check**, once per interval: refreshes the repository metadata, then counts the updates. Each host has its own fixed place in the interval (see [Many hosts](#many-hosts)).
- **Refresh**, right after a reboot, one minute after the service restarts and about 10 seconds after packages stop changing (for example after `apt upgrade` or `apt autoremove`): counts again from the metadata already on the host, without downloading anything.

The state is kept in `/run/zum`, so it is lost at a reboot. zum then counts the waiting packages and reports as soon as the service starts. In trap mode `Reboot required` and the update and removal problems with nothing left to install close at once. The full check keeps its usual time; if it was missed while the host was off, it runs within about an hour. In agent mode the problems close when the server next reads the host, within 5 minutes.

If the state cannot be sent, for example because the network is not up yet, zum sends it again every 5 seconds for up to 10 minutes.

### Many hosts

Hosts behind one public address should not all ask a repository or GitHub at the same moment, or the server may refuse them. zum therefore spreads the work:

- **Full checks** are spread over the whole interval: over 24 hours with `1d`, over one hour with `1h`. The place of a host comes from its name and machine ID, so it stays the same.
- **Looking for a new zum** is spread over the time set with `zum set update check`: 12 (default), 24 or 48 hours. If GitHub refuses, the host tries again after 1, 2 and then every 4 hours, each time shifted by up to 30 minutes.
- Refreshes after a reboot or a package change use only local data.

`zum check`, `zum status` and `zum upgrade` run at once. If you start them on many hosts together, they are not spread.

### Package groups

Each package is counted in one group only. Kernel takes precedence over security, and security over regular.

| Group | Debian, Ubuntu | Red Hat family |
|---|---|---|
| Kernel | `linux-image`, `linux-headers` and other kernel packages | `kernel` and `kernel-*` |
| Security | From an archive ending in `-security` | Covered by a security advisory in the repository |
| Regular | Everything else | Everything else |

On APT systems the numbers match a planned `apt full-upgrade`, including new dependencies. On DNF systems they are the packages with a newer version available, so `dnf upgrade` may install more, such as new dependencies.

A kernel security fix therefore appears under Kernel, not Security.

### Unused packages and old kernels

The numbers match what `apt autoremove` or `dnf autoremove` would remove. zum only reports them; it never removes anything.

- **Unused packages** were installed as dependencies and nothing needs them any more.
- **Old kernels** are counted by version, because one version is several packages (image, headers, modules). The running kernel and the previous one that APT keeps as a fallback are not counted. DNF removes old kernels itself when it installs a new one (`installonly_limit`), so on the Red Hat family this number is usually 0.

After `apt autoremove`, zum counts again and the problem closes if nothing is left. Check the list before you run it: a package you use directly may be listed because it was installed as a dependency. `sudo apt-mark manual <package>` keeps it.

### Reboot detection

A reboot is reported when either of these is true:

- The system asks for it: `/run/reboot-required` on Debian and Ubuntu, `dnf needs-restarting -r` on the Red Hat family.
- `/boot` contains a newer kernel of the same flavour than the one running.

### When a check fails

zum keeps the previous counts, sets `zum.valid` to 0 and puts the reason in `zum.error`. No trigger reacts to a single failure. If no check succeeds for the interval plus 24 hours, the missing-check problem appears.

## Upgrading zum

```bash
sudo zum upgrade
```

This downloads the latest GitHub release, verifies its SHA-256 checksum, package name and version, and installs it. `zum enable auto-upgrade` does the same automatically, at a different time on each host. It is off by default. `zum set update check` sets how often zum looks for a new version: every 12 (default), 24 or 48 hours.

**Import the template of the new release as well.** Until you do, Zabbix reports `Upgrade zum template to X` for upgraded hosts. After you do, hosts still running an older version report `Upgrade zum to X`.

zum reads the latest version from the public release page, not from the GitHub API, which allows only 60 anonymous requests per hour from one address. Only a private repository needs a token, in `/etc/zum/github-token`, owned by root with mode 600; zum then uses the API. Update checks and reporting to Zabbix work without GitHub.

## Files

| Path | Content |
|---|---|
| `/etc/zum/zum.conf` | Configuration |
| `/etc/zum/github-token` | GitHub token, only for a private repository |
| `/run/zum/state.json` | Last state, as sent to Zabbix |
| `/var/lib/zum/state.json` | Last good state, kept over a reboot: if the first check fails, the old numbers are reported instead of 0 |
| `/var/lib/zum/github.json` | Latest zum version seen on GitHub |
| `/run/zum/packages.json` | Names and versions of the waiting packages |
| `/run/zum/sender.json` | Result of the last send (trap mode) |
| `/etc/zabbix/zum-agent.conf` | `UserParameter` for the key `zum.raw` (agent mode) |
| `/usr/share/zum/` | Zabbix templates |
| `/usr/lib/zum/`, `/usr/bin/zum` | Program |

## Troubleshooting

Start with `sudo zum status` and `sudo journalctl -u zum`.

**"Zabbix did not accept the data"**
The server answered but refused the value. Check that:
- the host exists in Zabbix under exactly the name shown by `zum status`,
- the `zum-trap` template is linked to it,
- `{$ZUM.TRAPPER.HOSTS}` allows the address of the host.

After you link the template, the server may need a moment to load the change. Then run `sudo zum test`.

**"Cannot send to ADDRESS:PORT"**
The host cannot reach the server. Check the address, the port and the firewalls between them.

**No data in agent mode**
Query the agent from the Zabbix server:

```bash
zabbix_get -s HOST_ADDRESS -k zum.raw
```

If the connection is refused or closed, check that port 10050 is open on the host and that `Server` in the agent configuration contains the address the Zabbix server connects from. In an HA cluster this may be the address of the node, not the shared address.

**"Another package manager is still holding the APT lock"**
Another APT or dpkg process ran for more than 10 minutes. Wait until it ends, then run `sudo zum check`.

**The check fails while refreshing repositories**
zum treats an unreachable repository as an error, so that the numbers are never silently incomplete. Run `sudo apt update` or `sudo dnf makecache --refresh` to see which one fails.

**Which packages are waiting?**
`zum status` shows only the numbers. The list is in `/run/zum/packages.json`:

```bash
python3 -m json.tool /run/zum/packages.json
```

## Uninstalling

```bash
sudo apt remove zum     # keeps /etc/zum
sudo apt purge zum      # also deletes /etc/zum
sudo dnf remove zum     # keeps /etc/zum/zum.conf
```

This stops the service and removes zum's `Include` from the Zabbix agent configuration. The agent itself, the Zabbix repository and the agent options changed by zum stay. Unlink the template in Zabbix separately.

## Development

| Path | Content |
|---|---|
| `src/zum/` | Program (Python standard library, plus `python3-apt` on Debian) |
| `src/debian/`, `src/redhat/`, `src/systemd/` | Package scripts and the service |
| `build/build.py` | Builds the packages, templates and checksums |
| `build/templates.py` | Source of the Zabbix templates; do not edit the JSON files by hand |
| `install/` | Packages of the latest release |
| `tests/` | Tests |

```bash
python3 tests/test_zum.py     # run the tests
python3 build/build.py        # build both packages (needs rpmbuild)
python3 build/build.py deb    # build only the DEB package
```

To publish a release:

1. Change `VERSION` in `src/zum/zum_common.py` (format `X.Y.Z-R`).
2. Run the tests and build both packages once.
3. Commit the source together with `template/` and `install/`.
4. Create the GitHub release `vX.Y.Z-R` with exactly these files from `install/`: `zum.deb`, `zum.rpm` and `SHA256SUMS`. Do not rebuild in between: every build gives different checksums.
