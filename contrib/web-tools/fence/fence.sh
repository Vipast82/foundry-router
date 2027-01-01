#!/bin/sh
# Lets the web tools out to the public internet and nowhere else.
#
# The filter looks at the address a connection really goes to, after DNS and after every
# redirect. The tools' own checks do not all do that: Scrapling's, for one, only looks at
# addresses written in the URL, so a name that points to 192.168.0.x passes it.
#
# If a rule cannot be set the script ends, the container stops, and the tools lose their network.
set -eu

# Everything IANA lists as not public: this machine, private networks, carrier NAT (Tailscale
# lives there), link-local (cloud metadata), test ranges, multicast and reserved.
PRIVATE="0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12
192.0.0.0/24 192.0.2.0/24 192.168.0.0/16 198.18.0.0/15 198.51.100.0/24 203.0.113.0/24
224.0.0.0/4 240.0.0.0/4"

if [ "${1:-}" = "check" ]; then
    iptables -S OUTPUT | grep -qx -- "-P OUTPUT DROP" || exit 1
    for net in $PRIVATE; do iptables -C OUTPUT -d "$net" -j REJECT 2>/dev/null || exit 1; done
    if [ -e /proc/net/if_inet6 ]; then
        ip6tables -S OUTPUT | grep -qx -- "-P OUTPUT DROP" || exit 1
    fi
    exit 0
fi

iptables -P OUTPUT DROP             # closed while the rules are being written
iptables -F OUTPUT
iptables -A OUTPUT -o lo -j ACCEPT  # the tools' own parts, and Docker's DNS at 127.0.0.11
# answers to whoever called a tool (the Router is on the home network)
iptables -A OUTPUT -m conntrack --ctstate ESTABLISHED -j ACCEPT
for net in $PRIVATE; do iptables -A OUTPUT -d "$net" -j REJECT; done
iptables -A OUTPUT -j ACCEPT

# No IPv6 to the outside at all, so there is no second way around the list above. A machine
# without IPv6 has nothing to close.
if [ -e /proc/net/if_inet6 ]; then
    ip6tables -P OUTPUT DROP
    ip6tables -F OUTPUT
    ip6tables -A OUTPUT -o lo -j ACCEPT
    ip6tables -A OUTPUT -m conntrack --ctstate ESTABLISHED -j ACCEPT
fi

echo "fence: private addresses are refused, the public internet is open"
trap 'exit 0' TERM INT
while :; do sleep 3600 & wait $!; done
