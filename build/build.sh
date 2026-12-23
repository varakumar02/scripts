#!/usr/bin/env bash
#
# build.sh — AxionOS / LunarisOS OP9 (lemonade, lemonadep) build + publish wrapper
#
# Detects which ROM the tree is (Axion or Lunaris, see detect_rom), builds it
# the way that ROM builds (Axion: 'axion' lunch + 'ax -b'; Lunaris: 'lunch
# lineage_<device>-<release>-<type>' + 'm bacon'), retries
# automatically when the remote build server kills the compile for memory
# pressure ([MEMGUARD]), and publishes the finished zip to the web root
# ([PUBLISH]). OTA (incremental / target_files) is intentionally never
# touched — only the full zip is published.
#
# This script must live at the ROM root on the build server (copy it there;
# it is not itself part of the ROM tree). Run with --help for usage.

# --------------------------------------------------------------------------
# Config — edit these as needed. DOWNLOAD_BASE_URL in particular is expected
# to change; it's kept at the top on its own so it's easy to find.
# --------------------------------------------------------------------------
# Web root + download URL derive from the server username (override by exporting
# WEB_USER). Avoids a hardcoded folder that breaks when the account is renamed.
WEB_USER="${WEB_USER:-$(id -un 2>/dev/null)}"
[[ -n "$WEB_USER" ]] || WEB_USER="$(head -c 32 /dev/urandom | md5sum | cut -c1-12)"  # unresolved user: random name
DOWNLOAD_BASE_URL="https://ferrari.serverhive.in/${WEB_USER}"   # host is fixed; path follows the user
WEB_ROOT="/var/www/html/${WEB_USER}"                            # nothing outside this is ever touched

DEVICE="lemonade"
GMS_VARIANT="core"            # Axion GMS variant; override with -g/--gms (Lunaris: WITH_GMS in the device tree)
DEFAULT_BUILD_TYPE="userdebug"
JOBS="$(getconf _NPROCESSORS_ONLN)"   # not nproc: it obeys OMP_NUM_THREADS (4 on the server)

# [SEPOLICY] targets. selinux_policy is the one confirmed working; sepolicy
# is left here, commented, to re-enable without touching any logic below.
SEPOLICY_TARGETS=( selinux_policy )
# SEPOLICY_TARGETS=( sepolicy selinux_policy )

# [MEMGUARD] tuning — defaults matched to the current build server
# (251GiB RAM / ~197GiB used by other tenants / ~54GiB available typical,
# 255GiB swap that's ~always free). See plan doc for the reasoning.
MEMGUARD_MIN_AVAIL_GB=24
MEMGUARD_COUNT_SWAP=0
MEMGUARD_POLL_SECS=300
MEMGUARD_COOLDOWN_SECS=600
MEMGUARD_MAX_RETRIES=0   # 0 = unlimited

# Failure signatures that mean "the server killed the build for memory,
# retry" rather than "the code is broken, stop". The first is the actual
# signature observed on this server: soong_build gets SIGTERM'd by
# systemd-oomd / the hypervisor and just prints "Output:Terminated" — no
# "Out of memory" text anywhere, so that has to be matched explicitly.
MEMGUARD_PATTERNS=(
    'Output:Terminated'
    'signal: terminated'
    '^Terminated$'
    'Killed'
    'Out of memory'
    'oom-kill'
    'virtual memory exhausted'
    'Cannot allocate memory'
    'java\.lang\.OutOfMemoryError'
    'Java heap space'
    'GC overhead limit exceeded'
    'Resource temporarily unavailable'
    'posix_spawn failed'
)

# --------------------------------------------------------------------------
# End of user config
# --------------------------------------------------------------------------

ROM_ROOT="$(pwd)"
BUILD_LOG="$ROM_ROOT/build.log"
SCRIPT_NAME="$(basename "$0")"

FORCE_RETRY=0
DO_SEPOLICY=0
SEPOLICY_ONLY=0
CLEAN_MODE="clean"   # clean | installclean
DO_MEMGUARD=1
DO_PUBLISH=1
DO_CAMERA_CHECK=1
BUILD_TYPE=""
GMS_GIVEN=0
ROM="${ROM:-}"   # axion | lunaris; empty = detect from the tree

log() { printf '%s\n' "$*"; }
log_tagged() { printf '[%s] %s\n' "$1" "${*:2}"; }

usage() {
    cat <<EOF
Usage: ./$SCRIPT_NAME [eng|userdebug|user] [options]

  -d, --device NAME   target device (default: $DEVICE), e.g. lemonade, lemonadep
  -r, --rom NAME      axion or lunaris (default: detected from the tree)
  -g, --gms VARIANT   Axion GMS variant (default: $GMS_VARIANT): pico, core, gms|full, vanilla|va
                      (Lunaris has no variant: the device tree's WITH_GMS decides)
  -f, --force         [MEMGUARD] retry on ANY failure, not just memory kills
      --sepolicy      [SEPOLICY] run the sepolicy check before the full build
      --sepolicy-only [SEPOLICY] run only the sepolicy check, then exit
  -c, --clean         'rm -rf out/' before building (default)
  -i, --installclean  skip the 'rm -rf out/'
  -m, --no-memguard   single attempt, no retry loop
      --no-publish    build only, don't touch $WEB_ROOT
      --no-camera-check  [CAMERA] skip the vendor/oplus/camera(-blobs) check
  -j N                override job count (default: online CPUs = $JOBS)
  -h, --help          this help

Build type is the first positional arg. If omitted you'll be prompted
(default: $DEFAULT_BUILD_TYPE).
EOF
}

# --------------------------------------------------------------------------
# Arg parsing
# --------------------------------------------------------------------------
while [[ $# -gt 0 ]]; do
    case "$1" in
        eng|userdebug|user)
            if [[ -n "$BUILD_TYPE" ]]; then
                log "Error: multiple build types given ('$BUILD_TYPE' and '$1')."
                exit 1
            fi
            BUILD_TYPE="$1"
            shift
            ;;
        -d|--device)
            DEVICE="$2"
            if [[ -z "$DEVICE" ]]; then
                log "Error: -d/--device requires a name."
                exit 1
            fi
            shift 2
            ;;
        -r|--rom)
            ROM="$2"
            if [[ ! "$ROM" =~ ^(axion|lunaris)$ ]]; then
                log "Error: -r/--rom must be axion or lunaris."
                exit 1
            fi
            shift 2
            ;;
        -g|--gms)
            GMS_GIVEN=1
            GMS_VARIANT="$2"
            if [[ -z "$GMS_VARIANT" ]]; then
                log "Error: -g/--gms requires a variant name."
                exit 1
            fi
            shift 2
            ;;
        -f|--force) FORCE_RETRY=1; shift ;;
        --sepolicy) DO_SEPOLICY=1; shift ;;
        --sepolicy-only) DO_SEPOLICY=1; SEPOLICY_ONLY=1; shift ;;
        -c|--clean) CLEAN_MODE="clean"; shift ;;
        -i|--installclean) CLEAN_MODE="installclean"; shift ;;
        -m|--no-memguard) DO_MEMGUARD=0; shift ;;
        --no-publish) DO_PUBLISH=0; shift ;;
        --no-camera-check) DO_CAMERA_CHECK=0; shift ;;
        -j)
            JOBS="$2"
            if ! [[ "$JOBS" =~ ^[0-9]+$ ]]; then
                log "Error: -j requires a number, got '$JOBS'."
                exit 1
            fi
            shift 2
            ;;
        -h|--help) usage; exit 0 ;;
        *)
            log "Error: unrecognized argument '$1'."
            usage
            exit 1
            ;;
    esac
done

if [[ -z "$BUILD_TYPE" && "$SEPOLICY_ONLY" -eq 0 ]]; then
    if [[ -t 0 ]]; then
        read -r -p "Build type [eng|userdebug|user] (default: $DEFAULT_BUILD_TYPE): " BUILD_TYPE
        BUILD_TYPE="${BUILD_TYPE:-$DEFAULT_BUILD_TYPE}"
    else
        log "No build type given and not a TTY; defaulting to $DEFAULT_BUILD_TYPE."
        BUILD_TYPE="$DEFAULT_BUILD_TYPE"
    fi
fi
if [[ -n "$BUILD_TYPE" && ! "$BUILD_TYPE" =~ ^(eng|userdebug|user)$ ]]; then
    log "Error: invalid build type '$BUILD_TYPE'. Must be eng, userdebug, or user."
    exit 1
fi
# The axion lunch function only recognizes these GMS tokens; anything else is
# silently treated as a device name, so reject it here instead.
if [[ -n "$GMS_VARIANT" && ! "$GMS_VARIANT" =~ ^(pico|core|gms|full|vanilla|va)$ ]]; then
    log "Error: invalid GMS variant '$GMS_VARIANT'. Must be pico, core, gms, full, vanilla, or va."
    exit 1
fi

# --------------------------------------------------------------------------
# Safety guards
# --------------------------------------------------------------------------
case "$ROM_ROOT" in
    /run/media/tony/313b6705-b136-4599-99cd-f228ccafe70c*)
        log "Error: refusing to run from the read-only reference ROM mount:"
        log "  $ROM_ROOT"
        log "That tree must never be modified (rm -rf out/, m, etc). Run this"
        log "script from the actual build server's writable ROM checkout instead."
        exit 1
        ;;
esac

if [[ ! -f "$ROM_ROOT/build/envsetup.sh" ]]; then
    log "Error: $ROM_ROOT/build/envsetup.sh not found."
    log "Run this script from the root of the ROM tree."
    exit 1
fi

# Which ROM the tree is: Lunaris' version.mk sets LUNARIS_VERSION, Axion's
# envsetup defines the 'axion' lunch function.
detect_rom() {
    if grep -qs '^LUNARIS_VERSION' "$ROM_ROOT/vendor/lineage/config/version.mk"; then
        echo lunaris
    elif grep -qsE '^(function axion|axion ?\(\))' "$ROM_ROOT/build/make/envsetup.sh"; then
        echo axion
    fi
}
if [[ -z "$ROM" ]]; then
    ROM="$(detect_rom)"
    if [[ -z "$ROM" ]]; then
        log "Error: could not tell whether $ROM_ROOT is Axion or Lunaris; pass -r axion or -r lunaris."
        exit 1
    fi
fi
log_tagged ROM "$ROM"
if [[ "$ROM" == "lunaris" ]]; then
    if [[ "$GMS_GIVEN" -eq 1 ]]; then
        log_tagged ROM "ignoring -g $GMS_VARIANT: Lunaris takes GMS from the device tree (WITH_GMS)"
    fi
    GMS_VARIANT="device tree (WITH_GMS)"
    # lunch needs the release config name, e.g. bp4a
    LUNARIS_RELEASE="$(sed -n 's/^aosp_target_release=//p' "$ROM_ROOT/vendor/lineage/vars/aosp_target_release" 2>/dev/null)"
    if [[ -z "$LUNARIS_RELEASE" ]]; then
        log "Error: no aosp_target_release in vendor/lineage/vars/aosp_target_release."
        exit 1
    fi
fi

if [[ "$DO_PUBLISH" -eq 1 ]]; then
    case "$WEB_ROOT" in
        /var/www/html/*) ;;
        *)
            log "Error: WEB_ROOT ('$WEB_ROOT') is not under /var/www/html/ — refusing to publish."
            exit 1
            ;;
    esac
fi

# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

# MemAvailable (+ optionally SwapFree) in whole GB.
mem_available_gb() {
    awk -v count_swap="$MEMGUARD_COUNT_SWAP" '
        /^MemAvailable:/ { avail_kb = $2 }
        /^SwapFree:/     { swap_kb = $2 }
        END {
            total_kb = avail_kb + (count_swap ? swap_kb : 0)
            printf "%d", total_kb / 1024 / 1024
        }
    ' /proc/meminfo
}

swap_free_gb() {
    awk '/^SwapFree:/ { printf "%d", $2 / 1024 / 1024 }' /proc/meminfo
}

# Blocks until MemAvailable (+ swap, if configured) clears the threshold.
memguard_wait_for_memory() {
    local avail
    avail="$(mem_available_gb)"
    if (( avail >= MEMGUARD_MIN_AVAIL_GB )); then
        log_tagged MEMGUARD "MemAvailable ${avail}GB >= ${MEMGUARD_MIN_AVAIL_GB}GB threshold — proceeding."
        return 0
    fi
    log_tagged MEMGUARD "MemAvailable ${avail}GB < ${MEMGUARD_MIN_AVAIL_GB}GB — waiting (polling every ${MEMGUARD_POLL_SECS}s)..."
    while (( avail < MEMGUARD_MIN_AVAIL_GB )); do
        sleep "$MEMGUARD_POLL_SECS"
        avail="$(mem_available_gb)"
        log_tagged MEMGUARD "poll: MemAvailable ${avail}GB (need ${MEMGUARD_MIN_AVAIL_GB}GB)"
    done
    log_tagged MEMGUARD "MemAvailable ${avail}GB — proceeding."
}

# Scans the tail of build.log for a memory-kill signature. Returns 0 (match)
# or 1 (no match). Also cross-checks dmesg for a recent oom-kill entry if
# passwordless sudo is available.
memguard_is_memory_failure() {
    local tail_lines
    tail_lines="$(tail -n 200 "$BUILD_LOG" 2>/dev/null)"
    local pat
    for pat in "${MEMGUARD_PATTERNS[@]}"; do
        if grep -qE "$pat" <<<"$tail_lines"; then
            log_tagged MEMGUARD "failure matched pattern: $pat"
            return 0
        fi
    done
    if sudo -n true 2>/dev/null; then
        if sudo dmesg -T 2>/dev/null | tail -n 200 | grep -qi "oom-kill\|out of memory"; then
            log_tagged MEMGUARD "failure matched recent dmesg oom-kill entry"
            return 0
        fi
    fi
    return 1
}

human_size() {
    numfmt --to=iec-i --suffix=B "$1" 2>/dev/null || echo "${1}B"
}

# Lunch for the detected ROM. Runs inside the build subshells, after envsetup.
rom_lunch() {
    if [[ "$ROM" == "lunaris" ]]; then
        lunch "lineage_${DEVICE}-${LUNARIS_RELEASE}-${BUILD_TYPE}"
    else
        axion "$DEVICE" "$BUILD_TYPE" "$GMS_VARIANT"
    fi
}

# --------------------------------------------------------------------------
# [SEPOLICY]
# --------------------------------------------------------------------------
run_sepolicy() {
    log_tagged SEPOLICY "running: ${SEPOLICY_TARGETS[*]}"
    (
        cd "$ROM_ROOT" || exit 1
        # shellcheck disable=SC1091
        source build/envsetup.sh
        rom_lunch || exit 1
        for target in "${SEPOLICY_TARGETS[@]}"; do
            log_tagged SEPOLICY "m -j$JOBS $target"
            m "-j$JOBS" "$target" || exit 1
        done
    ) 2>&1 | tee -a "$BUILD_LOG"
    local rc=${PIPESTATUS[0]}
    if [[ $rc -ne 0 ]]; then
        log_tagged SEPOLICY "FAILED (exit $rc). See $BUILD_LOG."
        return $rc
    fi
    log_tagged SEPOLICY "passed."
    return 0
}

# --------------------------------------------------------------------------
# [CAMERA] — vendor/oplus/camera is open_oplus_camera (configuration and
# patches, no blobs); the patched blobs it builds from are a separate tree,
# vendor/oplus/camera-blobs, synced from the private open_oplus_camera_blobs
# repo or copied in by hand. The device trees inherit opluscamera.mk with
# inherit-product-if-exists, so a missing tree would otherwise build a ROM
# without the camera instead of failing.
# --------------------------------------------------------------------------
check_camera_blobs() {
    local cam="$ROM_ROOT/vendor/oplus/camera" blobs="$ROM_ROOT/vendor/oplus/camera-blobs"
    local f missing=0

    if [[ ! -f "$cam/opluscamera.mk" ]]; then
        log_tagged CAMERA "Error: $cam/opluscamera.mk not found — sync vendor/oplus/camera (open_oplus_camera)."
        return 1
    fi
    if [[ -d "$cam/proprietary" || ! -d "$cam/patches" ]]; then
        log_tagged CAMERA "Error: $cam is the old vendor_oplus_camera, not open_oplus_camera."
        log_tagged CAMERA "Update scripts/ to the varakumar02 manifest and repo sync vendor/oplus/camera."
        return 1
    fi
    for f in camera-blobs-vendor.mk Android.bp; do
        if [[ ! -f "$blobs/$f" ]]; then
            log_tagged CAMERA "Error: $blobs/$f not found — sync or copy in vendor/oplus/camera-blobs."
            return 1
        fi
    done

    # Every blob the generated makefiles name, whole or as .partNN pieces
    # (joined by vendor/oplus/camera/vendorsetup.sh when envsetup is sourced).
    while IFS= read -r f; do
        if [[ ! -f "$blobs/$f" && ! -f "$blobs/$f.part00" ]]; then
            log_tagged CAMERA "missing: vendor/oplus/camera-blobs/$f"
            missing=$(( missing + 1 ))
        fi
    done < <(grep -ohE 'proprietary/[^":, \\]+' "$blobs/Android.bp" "$blobs/camera-blobs-vendor.mk" | sort -u)
    if (( missing > 0 )); then
        log_tagged CAMERA "Error: $missing camera blob(s) missing from vendor/oplus/camera-blobs."
        return 1
    fi
    log_tagged CAMERA "open_oplus_camera and $(find "$blobs/proprietary" -type f | wc -l) blob files present."
    return 0
}

# --------------------------------------------------------------------------
# [BUILD] — one attempt. $1 is the clean mode: clean | installclean.
# --------------------------------------------------------------------------
run_build_attempt() {
    local mode="$1"

    if [[ "$mode" == "clean" ]]; then
        log_tagged BUILD "rm -rf out/"
        rm -rf "$ROM_ROOT/out"
    else
        if [[ "$ROM" == "lunaris" ]]; then
            log_tagged BUILD "out/ left intact"
        else
            log_tagged BUILD "out/ left intact — ax will still run its own unconditional 'm installclean'"
        fi
    fi

    (
        cd "$ROM_ROOT" || exit 1
        # shellcheck disable=SC1091
        source build/envsetup.sh
        rom_lunch || exit 1
        if [[ "$ROM" == "lunaris" ]]; then
            m bacon "-j$JOBS"
        else
            # -b (bacon), not -br (brunch) — ax's -br re-lunches via
            # brunch/breakfast and drops the job count on the way; -b runs
            # 'm bacon "$jCount"' directly and actually honors -j.
            ax -b "-j$JOBS" "$BUILD_TYPE"
        fi
    ) 2>&1 | tee -a "$BUILD_LOG"
    return "${PIPESTATUS[0]}"
}

# --------------------------------------------------------------------------
# [PUBLISH]
# --------------------------------------------------------------------------
find_output_zip() {
    local zip pattern="axion-*-${DEVICE}.zip"
    [[ "$ROM" == "lunaris" ]] && pattern="Lunaris-AOSP-${DEVICE}-*.zip"
    zip="$(grep -a 'Package Complete:' "$BUILD_LOG" | tail -n1 | sed -E 's/^Package Complete:[[:space:]]*//')"
    if [[ -n "$zip" && -f "$ROM_ROOT/$zip" ]]; then
        echo "$ROM_ROOT/$zip"
        return 0
    fi
    if [[ -n "$zip" && -f "$zip" ]]; then
        echo "$zip"
        return 0
    fi
    # Fallback: newest full zip, excluding OTA incremental / target_files.
    find "$ROM_ROOT/out/target/product/$DEVICE" -maxdepth 1 -type f \
        -name "$pattern" \
        ! -name "*INCREMENTAL*" ! -name "*target_files*" \
        -printf '%T@ %p\n' 2>/dev/null | sort -rn | head -n1 | cut -d' ' -f2-
}

publish_zip() {
    local zip="$1"
    if [[ -z "$zip" || ! -f "$zip" ]]; then
        log_tagged PUBLISH "Error: could not locate an output zip. Nothing published."
        return 1
    fi

    local name size avail_kb needed_kb
    name="$(basename "$zip")"
    size="$(stat -c%s "$zip")"
    log_tagged PUBLISH "found $name ($(human_size "$size"))"

    if ! mkdir -p "$WEB_ROOT" 2>/dev/null || [[ ! -w "$WEB_ROOT" ]]; then
        # Per-user folder unusable: make a random-named folder inside the first
        # directory under /var/www/html that accepts it (root included), or
        # via passwordless sudo. Stays inside /var/www/html either way.
        local rand base
        rand="$(head -c 32 /dev/urandom | md5sum | cut -c1-12)"
        log_tagged PUBLISH "$WEB_ROOT is not usable by '$WEB_USER'; trying a random folder ($rand) under /var/www/html/"
        while IFS= read -r base; do
            mkdir "$base/$rand" 2>/dev/null && { WEB_ROOT="$base/$rand"; break; }
        done < <(find /var/www/html -maxdepth 2 -type d -writable 2>/dev/null)
        if [[ ! -w "$WEB_ROOT" ]] && sudo -n mkdir -p "/var/www/html/$rand" 2>/dev/null \
                && sudo -n chown "$(id -u):$(id -g)" "/var/www/html/$rand"; then
            WEB_ROOT="/var/www/html/$rand"
        fi
        [[ -w "$WEB_ROOT" ]] && DOWNLOAD_BASE_URL="https://ferrari.serverhive.in/${WEB_ROOT#/var/www/html/}" \
            && log_tagged PUBLISH "using $WEB_ROOT"
    fi

    if [[ ! -w "$WEB_ROOT" ]]; then
        log_tagged PUBLISH "No folder under /var/www/html is writable by '$WEB_USER' and there is no passwordless sudo."
        log_tagged PUBLISH "Error: $WEB_ROOT is not writable by user '$WEB_USER'."
        log_tagged PUBLISH "Fix once: sudo mkdir -p '$WEB_ROOT' && sudo chown '$WEB_USER' '$WEB_ROOT'"
        log_tagged PUBLISH "Leaving $zip in place; nothing published."
        return 1
    fi

    avail_kb="$(df -Pk "$WEB_ROOT" | awk 'NR==2 {print $4}')"
    needed_kb=$(( size / 1024 * 110 / 100 ))
    if (( avail_kb < needed_kb )); then
        log_tagged PUBLISH "Error: not enough free space on $WEB_ROOT (have ${avail_kb}KB, need ~${needed_kb}KB)."
        log_tagged PUBLISH "Leaving $zip in place; nothing auto-deleted."
        return 1
    fi

    # Both ROMs bake the date into the zip name, so multiple builds the same
    # day produce the exact same filename. Every build gets a -N suffix
    # (starting at -1, never bare) so same-day builds are unambiguous at a
    # glance, and an existing file is never overwritten -- just pick the
    # first free number.
    local stem="${name%.zip}" final_name n=1
    while :; do
        final_name="${stem}-${n}.zip"
        [[ -e "$WEB_ROOT/$final_name" ]] || break
        n=$(( n + 1 ))
    done
    log_tagged PUBLISH "saving this build as $final_name"

    log_tagged PUBLISH "copying $final_name into $WEB_ROOT/ ..."
    cp "$zip" "$WEB_ROOT/${final_name}.part"
    mv "$WEB_ROOT/${final_name}.part" "$WEB_ROOT/${final_name}"

    local md5
    md5="$(md5sum "$WEB_ROOT/${final_name}" | awk '{print $1}')"
    echo "$md5  ${final_name}" > "$WEB_ROOT/${final_name}.md5"
    chmod 644 "$WEB_ROOT/${final_name}" "$WEB_ROOT/${final_name}.md5"

    PUBLISHED_NAME="$final_name"
    PUBLISHED_SIZE="$size"
    PUBLISHED_MD5="$md5"
    PUBLISHED_URL="${DOWNLOAD_BASE_URL}/${final_name}"
    return 0
}

# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

if [[ -f "$BUILD_LOG" ]]; then
    mv "$BUILD_LOG" "$BUILD_LOG.prev"
fi

if [[ "$DO_SEPOLICY" -eq 1 ]]; then
    run_sepolicy
    sepolicy_rc=$?
    if [[ "$SEPOLICY_ONLY" -eq 1 ]]; then
        exit $sepolicy_rc
    fi
    if [[ $sepolicy_rc -ne 0 ]]; then
        log "Aborting: sepolicy check failed, not starting the full build."
        exit $sepolicy_rc
    fi
fi

if [[ "$DO_CAMERA_CHECK" -eq 1 ]]; then
    check_camera_blobs 2>&1 | tee -a "$BUILD_LOG"
    if [[ ${PIPESTATUS[0]} -ne 0 ]]; then
        log "Aborting: camera check failed (use --no-camera-check to build without it)."
        exit 1
    fi
fi

start_ts=$(date +%s)
attempt=1
clean_mode="$CLEAN_MODE"

while true; do
    if [[ "$DO_MEMGUARD" -eq 1 ]]; then
        memguard_wait_for_memory
    fi

    log_tagged BUILD "attempt $attempt — MemAvailable $(mem_available_gb)GB, SwapFree $(swap_free_gb)GB"
    run_build_attempt "$clean_mode"
    build_rc=$?
    clean_mode="installclean"   # a MEMGUARD retry must never re-clean

    if [[ $build_rc -eq 0 ]]; then
        log_tagged BUILD "succeeded on attempt $attempt."
        break
    fi

    log_tagged BUILD "attempt $attempt failed (exit $build_rc)."

    if [[ "$DO_MEMGUARD" -eq 0 ]]; then
        log "MEMGUARD disabled (--no-memguard); not retrying."
        exit $build_rc
    fi

    should_retry=0
    if memguard_is_memory_failure; then
        should_retry=1
    elif [[ "$FORCE_RETRY" -eq 1 ]]; then
        log_tagged MEMGUARD "no memory-kill signature matched, but --force given — retrying anyway."
        should_retry=1
    fi

    if [[ "$should_retry" -eq 0 ]]; then
        log "Build failed and no memory-kill signature was found in the last 200 lines of $BUILD_LOG."
        log "Not auto-retrying (use -f/--force to retry regardless of cause). Tail of the log:"
        tail -n 40 "$BUILD_LOG"
        exit $build_rc
    fi

    if [[ "$MEMGUARD_MAX_RETRIES" -gt 0 && "$attempt" -ge "$MEMGUARD_MAX_RETRIES" ]]; then
        log_tagged MEMGUARD "reached MEMGUARD_MAX_RETRIES ($MEMGUARD_MAX_RETRIES). Giving up."
        exit $build_rc
    fi

    attempt=$(( attempt + 1 ))
    log_tagged MEMGUARD "cooling down ${MEMGUARD_COOLDOWN_SECS}s before attempt $attempt..."
    sleep "$MEMGUARD_COOLDOWN_SECS"
done

end_ts=$(date +%s)
elapsed=$(( end_ts - start_ts ))

PUBLISHED_NAME=""
PUBLISHED_SIZE=""
PUBLISHED_MD5=""
PUBLISHED_URL=""

zip="$(find_output_zip)"
# Sidecar next to the built zip -- otauploader.sh picks this one up.
if [[ -n "$zip" && -f "$zip" ]]; then
    log_tagged MD5 "writing ${zip##*/}.md5"
    ( cd "$(dirname "$zip")" && md5sum "$(basename "$zip")" > "$(basename "$zip").md5" )
fi

if [[ "$DO_PUBLISH" -eq 1 ]]; then
    publish_zip "$zip"
fi

{
    echo "=========================================="
    echo "         build.sh summary"
    echo "=========================================="
    echo "ROM          : $ROM"
    echo "Device       : $DEVICE"
    echo "Build type   : $BUILD_TYPE"
    echo "GMS variant  : $GMS_VARIANT"
    echo "Attempts     : $attempt"
    printf 'Elapsed      : %02d:%02d:%02d\n' $((elapsed/3600)) $((elapsed%3600/60)) $((elapsed%60))
    if [[ -n "$PUBLISHED_NAME" ]]; then
        echo "Zip          : $PUBLISHED_NAME ($(human_size "$PUBLISHED_SIZE"))"
        echo "MD5          : $PUBLISHED_MD5"
        echo "Download URL : $PUBLISHED_URL"
    else
        echo "Publish      : skipped or failed — see log above"
    fi
    echo "=========================================="
} | tee -a "$BUILD_LOG"
