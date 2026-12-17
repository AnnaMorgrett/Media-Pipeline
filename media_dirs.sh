#!/usr/bin/env bash
# media_dirs.sh - shared source-folder mapping for q.sh, normalize.sh, and move_assets.sh.
# Source it; do not run directly (running directly prints active mapped folders).

_MD_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -d "/data/data/com.termux" || -n "${TERMUX_VERSION:-}" ]]; then
    SD="${MEDIA_DIR:-/storage/emulated/0}"
else
    SD="${MEDIA_DIR:-$HOME/TermuxMedia}"
fi

_MD_VIDEO_OUT="$SD/Movies/NormalizedVideo"
_MD_QDIR="${QUEUE_DIR:-$_MD_DIR/data/queue}"
if [[ "$(basename "$_MD_QDIR")" == "queue" ]]; then
    _MD_DATA_DIR="$(dirname "$_MD_QDIR")"
else
    _MD_DATA_DIR="$_MD_QDIR"
fi
_MD_CONF="${PIPELINE_FOLDERS_CONF:-$_MD_DATA_DIR/folders.conf}"

# Format: relative_or_abs_dir|app_group|policy(consume|keep|off)|asset_subdir(- to skip)
_MD_BUILTIN_SOURCES=(
    "DCIM/TikTok|TikTok|consume|TikTok_Assets"
    "Pictures/TikTok|TikTok|consume|TikTok_Assets"
    "Movies/TikTok|TikTok|consume|TikTok_Assets"
    "Download/yt-dlp|yt-dlp|consume|TikTok_Assets"
    "Download/X|X|keep|-"
    "Pictures/Twitter|X|keep|-"
    "Movies/WhatsApp|WhatsApp|keep|-"
    "Movies/Telegram|Telegram|keep|-"
    "Download/Telegram|Telegram|keep|-"
    "Telegram/Telegram Video|Telegram|keep|-"
    "Movies/Instagram|Instagram|keep|-"
)

_md_trim() {
    local s="$1"
    s="${s#"${s%%[![:space:]]*}"}"
    s="${s%"${s##*[![:space:]]}"}"
    printf '%s' "$s"
}

_md_sanitize_name() {
    local s="$1"
    if [[ "$s" =~ ^[A-Za-z0-9._-]+$ && "$s" != "." && "$s" != ".." ]]; then
        printf '%s' "$s"
    fi
    return 0
}

_md_realpath() {
    local p="$1" parent base prp
    if [[ -d "$p" ]]; then
        (cd -P "$p" 2>/dev/null && pwd -P) || printf '%s' "$p"
    else
        parent="$(dirname "$p")"; base="$(basename "$p")"
        if [[ -d "$parent" ]]; then
            prp="$(cd -P "$parent" 2>/dev/null && pwd -P)"
            if [[ "$prp" == "/" ]]; then
                printf '/%s' "$base"
            else
                printf '%s/%s' "$prp" "$base"
            fi
        else
            printf '%s' "$p"
        fi
    fi
}

_md_is_excluded() {
    local abs="$1" rp sd_rp out_rp pic_rp
    [[ -n "$abs" ]] || return 0
    case "/$abs/" in */../*|*/./*) return 0 ;; esac
    rp="$(_md_realpath "$abs")"
    sd_rp="$(_md_realpath "$SD")"
    out_rp="$(_md_realpath "$_MD_VIDEO_OUT")"
    pic_rp="$(_md_realpath "$SD/Pictures")"
    [[ "$rp" == "/" || "$rp" == "$sd_rp" ]] && return 0
    [[ "$rp" == "$out_rp" || "$rp" == "$out_rp"/* ]] && return 0
    [[ "$rp" == "$pic_rp"/*_Assets || "$rp" == "$pic_rp"/*_Assets/* ]] && return 0
    return 1
}

# Prints existing, allowed source dirs as TSV: dir<TAB>group<TAB>policy<TAB>asset_subdir
# Entries in data/folders.conf override matching built-in paths (use policy=off to disable).
media_list_sources() {
    local -A seen=()
    local -a entries=()
    local line raw_path raw_group raw_policy raw_asset abs rp group asset_sub

    if [[ -f "$_MD_CONF" ]]; then
        while IFS= read -r line || [[ -n "$line" ]]; do
            line="${line%$'\r'}"
            line="$(_md_trim "$line")"
            [[ -z "$line" || "$line" == \#* ]] && continue
            entries+=("$line")
        done < "$_MD_CONF"
    fi
    entries+=("${_MD_BUILTIN_SOURCES[@]}")

    for line in "${entries[@]}"; do
        raw_path=""; raw_group=""; raw_policy=""; raw_asset=""
        IFS='|' read -r raw_path raw_group raw_policy raw_asset <<< "$line"
        raw_path="$(_md_trim "$raw_path")"
        raw_group="$(_md_trim "$raw_group")"
        raw_policy="$(_md_trim "$raw_policy")"
        raw_asset="$(_md_trim "${raw_asset:--}")"
        [[ -z "$raw_asset" ]] && raw_asset="-"

        [[ -n "$raw_path" ]] || continue
        if [[ "$raw_path" == /* ]]; then abs="$raw_path"; else abs="$SD/$raw_path"; fi
        while [[ "$abs" != "/" && "$abs" == */ ]]; do abs="${abs%/}"; done

        _md_is_excluded "$abs" && continue
        rp="$(_md_realpath "$abs")"
        [[ -n "${seen[$rp]+x}" ]] && continue
        seen["$rp"]=1

        [[ "$raw_policy" == "off" ]] && continue
        [[ "$raw_policy" == "consume" || "$raw_policy" == "keep" ]] || continue

        group="$(_md_sanitize_name "$raw_group")"
        [[ -n "$group" ]] || continue

        if [[ "$raw_asset" == "-" ]]; then
            asset_sub="-"
        else
            asset_sub="$(_md_sanitize_name "$raw_asset")"
            [[ -n "$asset_sub" ]] || asset_sub="-"
        fi

        [[ -d "$abs" ]] || continue
        printf '%s\t%s\t%s\t%s\n' "$abs" "$group" "$raw_policy" "$asset_sub"
    done
}

# Echoes the matching app group for a file's parent directory (exit 1 if none).
media_group_for_file() {
    local file="$1" fdir dir group _policy _asset
    fdir="$(_md_realpath "$(dirname "$file")")"
    while IFS=$'\t' read -r dir group _policy _asset; do
        [[ "$(_md_realpath "$dir")" == "$fdir" ]] && { printf '%s' "$group"; return 0; }
    done < <(media_list_sources)
    return 1
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    media_list_sources
fi
