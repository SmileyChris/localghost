#!/bin/sh
# Creates the hub's certificate authority, or checks the one that is there. With
# --print-root, stdout gets the public root and nothing else.
#
# A Traefik plugin does the work, so that this needs no image but the hub's own.
# Traefik always fails here, so what counts is whether the plugin left a root.
root_path=/var/lib/localghost-root
signer_path=/var/lib/localghost-ca
suffix=localhost
print_root=
for option; do
    case $option in
    --root-path=*) root_path=${option#*=} ;;
    --signer-path=*) signer_path=${option#*=} ;;
    --suffix=*) suffix=${option#*=} ;;
    --print-root) print_root=yes ;;
    *)
        echo "unknown option: $option" >&2
        exit 2
        ;;
    esac
done

work=$(mktemp -d) || exit 1
timeout 60 traefik \
    --global.checknewversion=false \
    --global.sendanonymoususage=false \
    --experimental.abortonpluginfailure=true \
    --experimental.localplugins.localghostBootstrap.modulename=github.com/SmileyChris/traefik-localghost-bootstrap \
    "--providers.plugin.localghostBootstrap.rootpath=$root_path" \
    "--providers.plugin.localghostBootstrap.signerpath=$signer_path" \
    "--providers.plugin.localghostBootstrap.suffix=$suffix" \
    "--providers.plugin.localghostBootstrap.resultpath=$work/root.pem" \
    >"$work/log" 2>&1

if ! [ -s "$work/root.pem" ]; then
    grep '^bootstrap failed: ' "$work/log" >&2 || cat "$work/log" >&2
    exit 1
fi
if [ "$print_root" ]; then
    cat "$work/root.pem"
else
    grep '^bootstrap complete' "$work/log" >&2
fi
