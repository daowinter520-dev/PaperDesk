#!/bin/bash
# Run by the Mac launcher over Lima SSH; never evaluated on the host.
set -euo pipefail
umask 077
export PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
unit=paperdesk-lima.service
vault=/mnt/paperdesk-vault
app="$HOME/PaperDesk"
fail() { echo "研报台：$*" >&2; exit 1; }
service() { systemctl --user "$@"; }
verify_vault() {
    mountpoint -q "$vault" && [[ -w $vault && -f $vault/.paperdesk-vault ]] || fail 'Mac 知识库未挂载或不可写，已停止。'
}
install_dependencies() {
    case "$(uname -m)" in
        aarch64) arch=arm64; digest=da0a631174eba380b2a1d51f9d364fa3812da433e72743c72471d4b5da59c69d ;;
        x86_64) arch=x64-baseline; digest=949e2ab72af9fd2d2037957e590c78f5d657cf87683a0f7cf3156358af0a8ebc ;;
        *) fail '不支持此 Linux 架构。' ;;
    esac
    sudo -n apt-get -o Acquire::Retries=3 update
    sudo -n env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get -o DPkg::Lock::Timeout=120 -o Acquire::Retries=3 install -y --no-remove --no-install-recommends python3 bubblewrap poppler-utils libgdk-pixbuf2.0-bin librsvg2-common fonts-dejavu-core fonts-noto-cjk ca-certificates curl git dbus-user-session
    local path=/usr/local/bin/opencode
    if [[ ! -e $path && ! -L $path ]]; then
        local tmp
        tmp=$(mktemp -d)
        curl -q -fLSs --retry 3 --proto '=https' --proto-redir '=https' --connect-timeout 25 --max-time 1200 \
            "https://github.com/anomalyco/opencode/releases/download/v1.18.3/opencode-linux-$arch.tar.gz" -o "$tmp/opencode.tar.gz"
        echo "$digest  $tmp/opencode.tar.gz" | sha256sum -c - || fail 'OpenCode 校验失败。'
        tar -xzf "$tmp/opencode.tar.gz" -C "$tmp"
        [[ -f $tmp/opencode && ! -L $tmp/opencode ]] || fail 'OpenCode 归档格式异常。'
        sudo -n install -m 0755 "$tmp/opencode" "$path"
    fi
}
install_app() {
    local digest=$1 source=$2 stage dest
    [[ $digest =~ ^[0-9a-f]{64}$ && $source =~ ^/tmp/pd\.[a-zA-Z0-9]+/core.zip$ ]] || fail '安装参数异常。'
    echo "$digest  $source" | sha256sum -c - || fail '程序包校验失败。'
    if [[ ! -e $app && ! -L $app ]]; then
        stage=$(mktemp -d "$HOME/.pd-stage.XXXXXXXX")
        python3 -I -m zipfile -e "$source" "$stage"
        chmod 700 "$stage/bin/sia"
        (cd "$stage" && python3 -B -m paperdesk.check)
        printf '%s\n' "$digest" > "$stage/.release"
        mv -T -n "$stage" "$app"
    fi
    [[ -f $app/.release && $(cat "$app/.release") == "$digest" ]] || fail '虚拟机已有其他版本，未覆盖。请使用原启动包。'
    mkdir -p "$HOME/.sia-paper" "$HOME/.config/systemd/user"
    if [[ ! -e $HOME/.sia-paper/vault && ! -L $HOME/.sia-paper/vault ]]; then
        ln -s "$vault" "$HOME/.sia-paper/vault"
    fi
    [[ $(readlink "$HOME/.sia-paper/vault") == "$vault" ]] || fail '已有其他知识库，未覆盖。'
    local snippets="$vault/.obsidian/snippets"
    [[ ! -L $vault/.obsidian && ! -L $snippets && ! -L $snippets/SIA-Reading.css ]] || fail '知识库样式目录存在链接，未写入。'
    mkdir -p "$snippets"
    if [[ ! -e $snippets/SIA-Reading.css ]]; then
        cp -n "$app/paperdesk/SIA-Reading.css" "$snippets/SIA-Reading.css"
    fi
    dest="$HOME/.config/systemd/user/$unit"
    if [[ ! -e $dest && ! -L $dest ]]; then
        cp -n "$app/macos/$unit" "$dest"
    fi
    cmp -s "$app/macos/$unit" "$dest" || fail '已有其他服务配置，未覆盖。'
    sudo -n loginctl enable-linger "$(id -un)"
    service daemon-reload
    service enable "$unit"
}
stop_if_idle() {
    [[ -f $HOME/.config/systemd/user/$unit ]] || fail '未确认本次安装的服务，未关闭虚拟机。'
    local status
    status=$(service show "$unit" --property=ActiveState --value)
    case "$status" in
        inactive|failed) return ;;
        active)
            cmp -s "$app/macos/$unit" "$HOME/.config/systemd/user/$unit" || fail '服务配置不匹配，未执行关闭。'
            (cd "$app" && python3 -B -m paperdesk --stop) ;;
        *) fail '服务正在切换状态，请稍后再试。' ;;
    esac
    for i in {1..15}; do
        status=$(service show "$unit" --property=ActiveState --value)
        if [[ $status == inactive ]]; then return; fi
        sleep 0.4
    done
    fail '精读、投递或其他操作尚未结束，未强制关闭。请稍后重试。'
}
main() {
    [[ $(id -un) == pd && $HOME == /home/pd && $(uname -s) == Linux ]] || fail '仅允许在 PaperDesk 专用虚拟机中运行。'
    if [[ $1 == stop ]]; then stop_if_idle; return; fi
    verify_vault
    case "$1" in
        install)
            install_dependencies </dev/null
            install_app "$2" "$3" </dev/null
            ;;
        check)
            cd "$app"
            python3 -B -m paperdesk.check
            [[ $(readlink "$HOME/.sia-paper/vault") == "$vault" ]] || fail '知识库关联异常。'
            service is-active --quiet "$unit" || fail '研报台服务未启动。'
            ;;
        start|restart)
            [[ -f $app/.release && $(cat "$app/.release") == "$2" ]] || fail '已安装版本与启动包不一致，请使用原启动包。'
            if [[ $1 == restart ]] && service is-active --quiet "$unit"; then
                cd "$app"
                python3 -B -m paperdesk --restart
            else
                service start "$unit"
            fi
            ;;
        identity)
            curl -q -fsS --noproxy '*' --max-time 3 -D - -o /dev/null http://127.0.0.1:8768/ | tr -d '\r' | awk '/^X-PaperDesk-Instance: /{print $2}'
            ;;
        link) cd "$app"; python3 -B -m paperdesk --link ;;
        *) fail '未知操作。' ;;
    esac
}
main "$@"
