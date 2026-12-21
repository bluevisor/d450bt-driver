#!/bin/bash
# Run from a reviewed, private checkout as the logged-in user.
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin LC_ALL=C
unset CDPATH CUPS_SERVER CUPS_USER
driver=/Library/Printers/D450BT
filter=$driver/rastertod450bt

die() { echo "$*" >&2; exit 1; }

# Match the entire URI field, treating discovery output as data.
unique_device() {
    local kind candidate extra matches=0
    while read -r kind candidate extra; do
        if [[ $kind == direct && $candidate == "$1" && -z $extra ]]; then
            matches=$((matches + 1))
        fi
    done
    [[ $matches == 1 ]]
}

enter_source() {
    case $1 in
        */*) cd -P -- "${1%/*}/" ;;
        *) cd -P -- . ;;
    esac
}

# macOS lpinfo can fail with "Bad file descriptor" when given -h.
# Only use the default scheduler after checking that it is local.
local_server() {
    server=$(/usr/bin/lpstat -H) || die "Cannot identify CUPS server"
    case $server in
        localhost:631|127.0.0.1:631|/private/var/run/cupsd|/var/run/cupsd) ;;
        /private/var/run/cups/cups.sock|/var/run/cups/cups.sock) ;;
        *) die "Expected the default local CUPS server" ;;
    esac
}

check_destination() {
    local devices
    local_server
    devices=$(/usr/sbin/lpinfo --include-schemes "${uri%%:*}" --timeout 30 -v) ||
        die "CUPS discovery failed"
    unique_device "$uri" <<< "$devices" || die "Device absent or ambiguous"
    check_queue
}

check_filter_paths() {
    [[ -d $driver && ! -L $driver && -f $filter && ! -L $filter ]] ||
        die "Expected a real driver directory and regular filter"
    local path
    for path in "$driver" "$filter"; do
        [[ $(/usr/bin/stat -f '%u:%g:%Lp' "$path") == 0:0:755 ]] ||
            die "Expected root:wheel and mode 755 on $path"
    done
}

verify_filter() {
    check_filter_paths
    /usr/bin/cmp -s "$1" "$filter" ||
        die "Installed filter differs from the expected build. Stop and check the installation."
}

# Updates only replace a known binary. Never create, edit or delete a queue.
check_existing() {
    local device jobs
    device=$(/usr/bin/lpstat -h "$server" -v "$queue") || die "Queue not found"
    [[ $device != *$'\n'* && ( $device == *" $uri" || $device == *"：$uri" ) ]] || die "Unexpected queue URI"
    jobs=$(/usr/bin/lpstat -h "$server" -o "$queue") || die "Cannot check jobs"
    [[ -z $jobs ]] || die "Clear the WCZ queue before updating. Do not retry printed jobs."
}

build_prior_filter() {
    local old=$1
    GIT_NO_LAZY_FETCH=1 /usr/bin/git --no-replace-objects cat-file blob "$old" > "$stage/old/rastertod450bt.c" ||
        die "Need the original Git checkout with the prior filter source"
    [[ $(/usr/bin/git hash-object --no-filters "$stage/old/rastertod450bt.c") == "$old" ]] ||
        die "Unexpected previous source"
    /usr/bin/env -i PATH="$PATH" TMPDIR="$stage" /usr/bin/clang -O2 -Wall \
        -Wno-deprecated-declarations -arch arm64 -arch x86_64 -o "$stage/old/filter" \
        -Isrc "$stage/old/rastertod450bt.c" src/minilzo/minilzo.c -lcups -lcupsimage -lm
}

change_filter() {
    # Both pinned Git blobs use the same raster header and miniLZO.
    local expected=$stage/old/filter replacement=$stage/filter
    check_filter_paths
    /bin/mkdir "$stage/old"
    build_prior_filter e30d2ce010c163bd8416273064f5bad76629f09d # 50643b1
    if [[ $change == --rollback ]]; then
        expected=$stage/filter
        replacement=$stage/old/filter
    else
        if ! /usr/bin/cmp -s "$expected" "$filter"; then
            build_prior_filter 38af9080dfac882446943f1a6047138c113e62fb # 9a02334
        fi
        echo "Direct WCZ mode sends without pacing and allows unconfirmed delivery on silence or ACK alone."
    fi
    verify_filter "$expected"
    printf '%s filter for %s on %s? Type the queue name to proceed: ' "$change" "$queue" "$uri"
    read -r answer
    [[ $answer == "$queue" ]] || die "Canceled"
    /usr/bin/sudo -v
    check_existing
    verify_filter "$expected"
    /usr/bin/sudo /usr/bin/install -S -o root -g wheel -m 755 "$replacement" "$filter"
    verify_filter "$replacement"
    echo "Filter verified. No queue settings changed or jobs submitted."
}

main() {
    local check_only=0 resume=0 server change=""
    case ${1:-} in
        --check) check_only=1; shift ;;
        --resume) resume=1; shift ;;
        --update|--rollback) change=$1; shift ;;
    esac
    [[ $# == 2 ]] || die "Usage: $0 [--check|--resume|--update|--rollback] D450BT|WCZ245BT-experimental 'device-uri'"
    case $1 in
        D450BT) queue=D450BT ;;
        WCZ245BT-experimental)
            queue=WCZ245BT-experimental
            echo "Experimental only. WCZ identity and TSPL compatibility are unverified." >&2 ;;
        *) die "Unknown model" ;;
    esac
    uri=$2
    [[ $uri =~ ^(bluetooth|usb)://[a-zA-Z0-9][a-zA-Z0-9._:/%?=+\&-]*$ ]] ||
        die "Expected an explicit Bluetooth or USB URI"
    if (( check_only )); then
        check_destination
        printf 'Unique URI %s, queue name %s available. No changes made.\n' "$uri" "$queue"
        return 0
    fi
    [[ $EUID != 0 && -t 0 && -t 1 ]] || die "Run interactively without sudo"
    enter_source "$0"
    [[ -d /Library/Printers && ! -L /Library/Printers ]] ||
        die "Missing or unsafe /Library/Printers"
    [[ $(/usr/bin/stat -f '%u' /Library/Printers) == 0 ]] || die "Unexpected owner"
    mode=$(/usr/bin/stat -f '%Lp' /Library/Printers)
    (( (8#$mode & 0022) == 0 )) || die "Writable printer directory"
    [[ ! -L ppd && -f ppd/D450BT.ppd && ! -L ppd/D450BT.ppd ]] || die "Unsafe PPD"
    if [[ -n $change ]]; then
        [[ $queue == WCZ245BT-experimental && $uri == bluetooth://* ]] ||
            die "This update only supports the experimental WCZ Bluetooth queue"
        local_server
        check_existing
    else
        if (( !resume )); then
            [[ ! -e $driver && ! -L $driver ]] || die "Driver path already exists"
        fi
        echo "Checking device and queue availability..."
        check_destination
    fi

    # A forced TCP connection can prompt for a separate CUPS root password.
    # Only administer the verified local Unix socket, never fall back to TCP.
    [[ $server == /* ]] || die "Queue creation needs the local CUPS socket (lpstat -H)"

    umask 077
    stage=$(/usr/bin/mktemp -d /private/tmp/d450bt.XXXXXXXX)
    readonly stage
    # Clang can leave additional files in TMPDIR. Remove only our own
    # mktemp directory, without sudo, including on an lpadmin failure.
    [[ $stage == /private/tmp/d450bt.???????? && -d $stage && -O $stage && ! -L $stage ]] ||
        die "Unexpected temporary directory"
    trap '/bin/rm -rf "$stage"' EXIT
    /usr/bin/env -i PATH="$PATH" TMPDIR="$stage" /usr/bin/clang -O2 -Wall \
        -Wno-deprecated-declarations -arch arm64 -arch x86_64 -o "$stage/filter" \
        src/rastertod450bt.c src/minilzo/minilzo.c -lcups -lcupsimage -lm
    if [[ -n $change ]]; then
        change_filter
        return
    fi
    /usr/bin/sed "s| 0 rastertod450bt\"| 0 $filter\"|" ppd/D450BT.ppd > "$stage/driver.ppd"
    /usr/bin/grep -Fqx "*cupsFilter: \"application/vnd.cups-raster 0 $filter\"" "$stage/driver.ppd" ||
        die "Unexpected filter declaration"
    if (( resume )); then
        verify_filter "$stage/filter"
        echo "Installed filter matches the fresh build. Only the queue will be created."
    fi
    printf 'Create unshared %s on %s? Type the queue name to proceed: ' "$queue" "$uri"
    read -r answer
    [[ $answer == "$queue" ]] || die "Canceled"
    /usr/bin/sudo -v
    echo "Administrator authentication succeeded."
    if (( !resume )); then
        echo "Installing the filter..."
        /usr/bin/sudo /bin/mkdir -m 755 "$driver"
        /usr/bin/sudo /usr/bin/install -o root -g wheel -m 755 "$stage/filter" "$filter"
    fi
    echo "Rechecking local destinations..."
    check_queue
    verify_filter "$stage/filter"
    echo "Creating the unshared CUPS queue via $server..."
    echo "If CUPS asks for a root password, cancel with Ctrl+C."
    /usr/bin/sudo /usr/sbin/lpadmin -h "$server" -p "$queue" -E -v "$uri" \
        -P "$stage/driver.ppd" -o printer-is-shared=false
    /usr/bin/lpstat -h "$server" -v "$queue"
}

check_queue() {
    local names configured
    configured=$(/usr/bin/lpstat -h "$server" -v 2>&1) || {
        # Apple CUPS may use the system language even with LC_ALL=C.
        # Accept only known empty-list diagnostics. Still require -e below.
        case $configured in
            "lpstat: No destinations added."|"lpstat: 沒有加入目標。") configured= ;;
            *) die "Cannot query local queues" ;;
        esac
    }
    names=$(/usr/bin/lpstat -h "$server" -e) || die "Cannot list destinations"
    reject_existing "$configured" "$names"
}

reject_existing() {
    local configured=$1 names=$2 name
    shopt -s nocasematch
    while IFS= read -r name; do
        case $name in
            "device for $queue:"*) die "Queue already exists" ;;
        esac
    done <<< "$configured"
    while IFS= read -r name; do
        case ${name%%/*} in
            "$queue") die "Destination already exists" ;;
        esac
    done <<< "$names"
    shopt -u nocasematch
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
    main "$@"
fi
