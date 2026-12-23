Name:           @NAME@
Version:        @UPSTREAM@
Release:        @RELEASE@
Summary:        @SUMMARY@
License:        Proprietary
URL:            https://github.com/g1n10l/Zabbix-Updates-Monitor
BuildArch:      noarch
Source0:        zum-payload.tar.gz
Conflicts:      @OTHER@
Requires:       python3, dnf, dnf-plugins-core, systemd, policycoreutils, policycoreutils-python-utils, libselinux-utils

%description
Checks automatically whether package updates are waiting (regular, security,
kernel) and whether the host needs a reboot, and reports the state to Zabbix
through the Zabbix agent or the trapper protocol.

%prep
%setup -q -c -T
tar -xzf %{SOURCE0}

%build

%install
install -Dm755 zum %{buildroot}/usr/bin/zum
install -d %{buildroot}/usr/lib/zum %{buildroot}/usr/share/zum %{buildroot}/etc/zum
install -m644 zum_*.py %{buildroot}/usr/lib/zum/
install -m644 variant-* %{buildroot}/usr/share/zum/
install -m644 zum-agent.json zum-trap.json %{buildroot}/usr/share/zum/
install -Dm644 zum.service %{buildroot}%{_unitdir}/zum.service

%post
mkdir -p /etc/zum /run/zum
chmod 755 /etc/zum /run/zum
/usr/bin/zum init
# begin gui
# zum-gui: open the configuration form at the first installation, on a terminal.
if [ "$1" -eq 1 ]; then
  if (: </dev/tty) 2>/dev/null; then
    ZUM_IN_PACKAGE=1 /usr/bin/zum -gui </dev/tty >/dev/tty 2>&1 || :
  else
    echo 'No terminal for the configuration form: defaults saved, run zum -gui later.'
  fi
fi
# end gui
ZUM_IN_PACKAGE=1 /usr/bin/zum apply --package || :
if [ -d /run/systemd/system ]; then
    systemctl daemon-reload || :
    if [ "$1" -eq 1 ]; then
        # First installation: start now and at boot (systemctl disable zum turns that off).
        systemctl enable --now zum.service >/dev/null 2>&1 || :
    else
        # Upgrade: keep the choice of the administrator (stopped / disabled stays so).
        systemctl try-restart zum.service || :
    fi
fi
echo '@NAME@ installed. Configure: @CONFIGURE@; state: zum status'

%preun
# Switching to the other variant (zum <-> zum-gui): it keeps the configuration.
if [ "$1" -eq 0 ] && [ ! -e /usr/share/zum/variant-@OTHER@ ]; then
    [ ! -d /run/systemd/system ] || systemctl disable --now zum.service >/dev/null 2>&1 || :
    rm -rf /run/zum
    restart=0
    for config in /etc/zabbix/zabbix_agentd.conf /etc/zabbix/zabbix_agent2.conf; do
        [ -f "$config" ] || continue
        if grep -Fqx 'Include=/etc/zabbix/zum-agent.conf' "$config"; then
            sed -i '\|^Include=/etc/zabbix/zum-agent.conf$|d' "$config"
            [ ! -e /sys/fs/selinux/enforce ] || restorecon "$config" || :
            restart=1
        fi
    done
    rm -f /etc/zabbix/zum-agent.conf
    if [ "$restart" = 1 ] && [ -d /run/systemd/system ]; then
        for unit in zabbix-agent2.service zabbix-agent.service; do
            if systemctl is-active --quiet "$unit"; then systemctl restart "$unit" || :; fi
        done
    fi
fi

%postun
if [ "$1" -eq 0 ] && [ ! -e /usr/share/zum/variant-@OTHER@ ]; then
    if [ -e /sys/fs/selinux/enforce ] && semanage fcontext -l -C 2>/dev/null | grep -F '/run/zum(/.*)?' >/dev/null; then
        semanage fcontext -d '/run/zum(/.*)?' || :
    fi
    [ ! -d /run/systemd/system ] || systemctl daemon-reload || :
fi

%files
/usr/bin/zum
/usr/lib/zum
/usr/share/zum
%{_unitdir}/zum.service
%dir /etc/zum
