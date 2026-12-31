#!/bin/sh
# setpriv drops the run user under no-new-privileges, so it cannot undo the rules.
set -eu

MODE=${OPENSCIENTIST_FIREWALL_MODE:-airgap}
RUN_AS=${OPENSCIENTIST_FIREWALL_RUN_AS:-agent}

# One entry per line, so the default IFS splits both this list and getent's addresses.
# Splitting on commas alone folded a host's several A records into one word, which nft
# rejected as a rule spanning several lines.
ALLOW=$(printf '%s' "${OPENSCIENTIST_FIREWALL_ALLOW:-}" | tr ',' '\n')

# Read IPv4 addresses, including the launcher's pinned host entries.
resolve_ipv4() {
    getent ahostsv4 "$1" 2>/dev/null | awk '{ print $1 }' | sort -u
}

accept_rules=""
for entry in $ALLOW; do
    host="${entry%:*}"
    port="${entry##*:}"
    # An entry with no colon lands here as port=host, so rejecting a non-numeric
    # port covers that too. Anything malformed would render as invalid nft syntax.
    case "$port" in
        '' | *[!0-9]*) continue ;;
    esac
    [ -n "$host" ] || continue
    for ip in $(resolve_ipv4 "$host"); do
        accept_rules="${accept_rules}        ip daddr ${ip} tcp dport ${port} accept
"
    done
done

# /proc/net/route stores the gateway little-endian, so the octets read reversed.
gateway_rule=""
if [ "$MODE" = "restrict" ]; then
    # The command substitution strips the newline, so a non-empty rule gets
    # one back or it fuses with the chain's closing brace.
    gateway_rule=$(awk '
        function hex2dec(h,  i, c, v) {
            v = 0
            for (i = 1; i <= length(h); i++) {
                c = substr(h, i, 1)
                v = v * 16 + index("0123456789abcdef", tolower(c)) - 1
            }
            return v
        }
        NR > 1 && $2 == "00000000" {
            h = $3
            print "        ip daddr " hex2dec(substr(h, 7, 2)) "." hex2dec(substr(h, 5, 2)) "." hex2dec(substr(h, 3, 2)) "." hex2dec(substr(h, 1, 2)) " drop"
            exit
        }' /proc/net/route)
    if [ -n "$gateway_rule" ]; then
        gateway_rule="${gateway_rule}
"
    fi
fi

# The range drops protect neighbours only while their addresses are private.
onlink_rules=""
if [ "$MODE" = "restrict" ]; then
    onlink_rules=$({
        awk '
            function hex2dec(h,  i, c, v) {
                v = 0
                for (i = 1; i <= length(h); i++) {
                    c = substr(h, i, 1)
                    v = v * 16 + index("0123456789abcdef", tolower(c)) - 1
                }
                return v
            }
            function bits(v,  c) {
                c = 0
                while (v > 0) { c += v % 2; v = int(v / 2) }
                return c
            }
            NR > 1 && $1 != "lo" && $3 == "00000000" && $8 != "00000000" {
                flags = hex2dec($4)
                # Skip routes that are down (RTF_UP) or reject traffic (RTF_REJECT).
                if (flags % 2 == 0 || int(flags / 512) % 2 == 1) next
                h = $2
                print "        ip daddr " hex2dec(substr(h, 7, 2)) "." hex2dec(substr(h, 5, 2)) "." hex2dec(substr(h, 3, 2)) "." hex2dec(substr(h, 1, 2)) "/" bits(hex2dec($8)) " drop"
            }' /proc/net/route
        if [ -r /proc/net/ipv6_route ]; then
            # Multicast routes stay open, since neighbour discovery solicits through them.
            awk '
                function hex2dec(h,  i, c, v) {
                    v = 0
                    for (i = 1; i <= length(h); i++) {
                        c = substr(h, i, 1)
                        v = v * 16 + index("0123456789abcdef", tolower(c)) - 1
                    }
                    return v
                }
                $10 != "lo" && $5 == "00000000000000000000000000000000" && $2 != "00" && substr($1, 1, 2) != "ff" {
                    flags = hex2dec($9)
                    if (flags % 2 == 0 || int(flags / 512) % 2 == 1) next
                    address = ""
                    for (i = 0; i < 8; i++) address = address (i ? ":" : "") substr($1, i * 4 + 1, 4)
                    print "        ip6 daddr " address "/" hex2dec($2) " drop"
                }' /proc/net/ipv6_route
        fi
    } | LC_ALL=C sort -u)
    if [ -n "$onlink_rules" ]; then
        onlink_rules="${onlink_rules}
"
    fi
fi

# Outside a compose stack /etc/resolv.conf names the host's resolvers, which sit in a
# private range, so pin their port 53 above the range drops.
dns_rules=""
if [ "$MODE" = "restrict" ]; then
    for ns in $(awk '$1 == "nameserver" { print $2 }' /etc/resolv.conf | sort -u); do
        case "$ns" in
            *:*) family=ip6 ;;
            *) family=ip ;;
        esac
        dns_rules="${dns_rules}        ${family} daddr ${ns} udp dport 53 accept
        ${family} daddr ${ns} tcp dport 53 accept
"
    done
    # Docker's embedded resolver forwards lookups from inside this namespace as root,
    # to resolvers the drops may cover. The run user is never root.
    dns_rules="${dns_rules}        meta skuid 0 meta l4proto { tcp, udp } th dport 53 accept
"
fi

# Nothing in a run serves the network. A listener a neighbour reached would answer
# through the established rule of the output chain and carry data out of the run.
input_chain='    chain input {
        type filter hook input priority 0; policy drop;
        iif "lo" accept
        ct state established,related accept
        icmpv6 type { nd-neighbor-solicit, nd-neighbor-advert } accept
    }
'

if [ "$MODE" = "restrict" ]; then
    # The exceptions precede the range drops, so a web service on the bridge
    # stays open on its port although the bridge itself is a private range.
    nft -f - <<NFT
table inet airgap {
    chain output {
        type filter hook output priority 0; policy accept;
        oif "lo" accept
        ct state established,related accept
        icmpv6 type { nd-neighbor-solicit, nd-neighbor-advert } accept
${accept_rules}${dns_rules}        ip daddr 169.254.0.0/16 drop
        ip daddr 10.0.0.0/8 drop
        ip daddr 172.16.0.0/12 drop
        ip daddr 192.168.0.0/16 drop
        ip daddr 100.64.0.0/10 drop
        ip daddr 168.63.129.16 drop
        ip6 daddr fe80::/10 drop
        ip6 daddr fc00::/7 drop
        ip6 daddr fd00:ec2::254 drop
${onlink_rules}${gateway_rule}    }
${input_chain}}
NFT
else
    # Docker forwards embedded DNS outside this namespace, including after DNAT.
    nft -f - <<NFT
table inet airgap {
    chain output {
        type filter hook output priority 0; policy drop;
        ip daddr 127.0.0.11 drop
        oif "lo" accept
        ct state established,related accept
${accept_rules}    }
${input_chain}}
NFT
fi

# The harness and its children must not leave world-readable files in the job
# tree, so set the umask here; setpriv drops it down to the run user.
umask 0007

# setpriv keeps Docker's HOME=/root (root entrypoint), unreadable by the run uid.
export HOME=/home/${RUN_AS}
if [ "$#" -eq 0 ]; then
    set -- python /agent-entrypoint.py
fi
exec setpriv --reuid=${RUN_AS} --regid=jobs --init-groups --inh-caps=-all --bounding-set=-all "$@"
