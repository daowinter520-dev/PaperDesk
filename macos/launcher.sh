#!/bin/bash
# macOS ships Bash 3.2. Do not depend on Homebrew, Python or GNU utilities here.
set -euo pipefail
set +x
umask 077
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
unset SSH LIMA_INSTANCE LIMA_SHELLENV_ALLOW LIMA_SSH_PORT_FORWARDER
export LIMA_HOME="$HOME/.pd-lima"
vm=paperdesk
vault="$HOME/PaperDesk-Vault"
runtime="$LIMA_HOME/_runtime/lima-2.3.1"
ctl="$runtime/bin/limactl"
ready="$LIMA_HOME/_runtime/installed"
root=$(cd "$(dirname "$0")" && pwd -P)
fail() { printf '\n研报台：%s\n' "$*" >&2; exit 1; }
lima() { PATH="$PATH:$runtime/bin" "$ctl" --tty=false "$@"; }
guest() { lima shell --workdir=/ -- "$vm" /bin/bash -s -- "$@" < "$root/guest.sh"; }
status() { lima list --format '{{.Name}} {{.Status}}' | awk '$1=="paperdesk"{print $2}'; }
sha() { shasum -a 256 "$1" | awk '{print $1}'; }
platform() {
    [[ $(uname -s) == Darwin ]] || fail '这是 macOS 专用启动包。'
    [[ $EUID != 0 ]] || fail '请用普通账户打开，不要使用 sudo。'
    local version
    version=$(sw_vers -productVersion)
    [[ ${version%%.*} -ge 14 ]] || fail '此预览版要求 macOS 14 或更高版本。'
    [[ $(sysctl -n kern.hv_support 2>/dev/null) == 1 ]] || fail '系统未提供硬件虚拟化支持。'
    arch=$(uname -m)
    if [[ $(sysctl -n hw.optional.arm64 2>/dev/null || true) == 1 ]]; then arch=arm64; fi
    case "$arch" in
        arm64) pin=79d2b6c357cfd1c4a93ead440d7f545c5b5e159d1c2090c4a2b418cfa4198bc1 ;;
        x86_64) pin=56a2c9f6a78267d333ebd48da3e254898dc5dce81eb16757e8908404de909baf ;;
        *) fail '目前仅支持 Apple Silicon 和 Intel Mac。' ;;
    esac
    echo "研报台 · macOS $version / $arch"
}
private_dir() {
    local dir=$1 marker=$2
    [[ ! -L $dir ]] || fail "拒绝使用链接目录：$dir"
    if [[ ! -e $dir ]]; then
        mkdir -m 700 "$dir"
        printf 'PaperDesk v4\n' > "$dir/$marker"
    fi
    [[ -d $dir && -O $dir && -f $dir/$marker && ! -L $dir/$marker && $(cat "$dir/$marker") == 'PaperDesk v4' ]] || fail "已有其他目录或标记缺失，未覆盖：$dir"
}
install_lima() {
    local stage archive
    if [[ ! -x $ctl ]]; then
        echo '① 下载并校验 Lima 2.3.1（仅安装在当前用户目录）…'
        mkdir -p "$LIMA_HOME/_runtime"
        stage=$(mktemp -d "$LIMA_HOME/_runtime/install.XXXXXXXX")
        archive="$stage/lima.tar.gz"
        curl -q -fLS --retry 3 --proto '=https' --proto-redir '=https' --connect-timeout 25 --max-time 1200 \
            "https://github.com/lima-vm/lima/releases/download/v2.3.1/lima-2.3.1-Darwin-$arch.tar.gz" -o "$archive"
        [[ $(sha "$archive") == "$pin" ]] || fail 'Lima 文件校验失败，已中止。'
        mkdir "$stage/lima"
        tar -xzf "$archive" -C "$stage/lima"
        [[ -x $stage/lima/bin/limactl && ! -e $runtime ]] || fail '运行目录冲突或下载格式错误。'
        mv "$stage/lima" "$runtime"
    fi
    [[ $(lima --version) == 'limactl version 2.3.1' ]] || fail '未能确认 Lima 版本。'
}
boot() {
    state=$(status)
    case "$state" in
        '')
            [[ ! -e $ready && ! -e $LIMA_HOME/$vm ]] || fail '原虚拟机记录异常，已保留数据，不会重建。'
            echo '② 正在创建专用 Ubuntu 虚拟机，首次需要下载系统镜像，请保持联网…'
            lima create --name="$vm" "$root/lima.yaml"
            lima start --timeout=20m "$vm" ;;
        Stopped) echo '正在启动研报台虚拟机…'; lima start --timeout=20m "$vm" ;;
        Running) echo '虚拟机已运行，复用原实例。' ;;
        *) fail "虚拟机当前状态：$state。请稍后再试，不要重置虚拟机。" ;;
    esac
}
deploy() {
    local tmp
    echo '③ 部署精读引擎、PDF 工具和 Linux 沙箱…'
    tmp=$(lima shell --workdir=/ -- "$vm" mktemp -d /tmp/pd.XXXXXXXX </dev/null)
    [[ $tmp =~ ^/tmp/pd\.[a-zA-Z0-9]+$ ]] || fail '无法建立虚拟机临时目录。'
    lima copy --backend=scp "$root/core.zip" "$vm:$tmp/core.zip"
    guest install "$digest" "$tmp/core.zip"
    printf '%s\n' "$digest" > "$ready.new.$$"
    mv -n "$ready.new.$$" "$ready"
}
verify_port() {
    local remote='' local_id='' attempt
    for attempt in {1..30}; do
        if [[ -z $remote ]]; then remote=$(guest identity 2>/dev/null || true); fi
        local_id=$(curl -q -fsS --noproxy '*' --max-time 2 -D - -o /dev/null http://127.0.0.1:8768/ 2>/dev/null | tr -d '\r' | awk '/^X-PaperDesk-Instance: /{print $2}' || true)
        if [[ $remote =~ ^[a-f0-9]{32}$ && $remote == "$local_id" ]]; then return; fi
        sleep 1
    done
    fail '无法确认本机 8768 端口连接的是本次研报台。未打开私有入口。请检查端口占用和虚拟机状态。'
}
open_ui() {
    local url
    url=$(guest link)
    [[ $url =~ ^http://127\.0\.0\.1:8768/#[0-9a-f]{64}$ ]] || fail '未取得有效本地入口。'
    # Give AppleScript a validated URL over stdin, never as a process argument.
    printf 'open location "%s"\n' "$url" | osascript - >/dev/null 2>/dev/null || fail '无法打开默认浏览器，请检查系统权限后再次双击启动。'
    echo "已打开工作台。关闭终端或标签页不会停止后台。知识库：$vault"
}
autostart() {
    local dir="$HOME/Library/LaunchAgents" label=dev.paperdesk.lima.v4 plist
    plist="$dir/$label.plist"
    [[ -f $ready && -x $ctl && -f $LIMA_HOME/$vm/lima.yaml ]] || fail '请先完成安装。'
    mkdir -p "$dir"
    if [[ ! -e $plist && ! -L $plist ]]; then
        if [[ $1 == disable ]]; then echo '未启用登录自启。'; return; fi
        local temp
        temp=$(mktemp "$dir/.paperdesk.XXXXXXXX")
        cat > "$temp" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>dev.paperdesk.lima.v4</string>
<key>RunAtLoad</key><true/>
<key>ProgramArguments</key><array><string>/bin/bash</string><string>-c</string>
<string>export LIMA_HOME="$HOME/.pd-lima"; export PATH="/usr/bin:/bin:/usr/sbin:/sbin:$LIMA_HOME/_runtime/lima-2.3.1/bin"; test -f "$LIMA_HOME/paperdesk/lima.yaml" &amp;&amp; test ! -L "$HOME/PaperDesk-Vault" &amp;&amp; test -f "$HOME/PaperDesk-Vault/.paperdesk-vault" &amp;&amp; exec "$LIMA_HOME/_runtime/lima-2.3.1/bin/limactl" --tty=false start --foreground --timeout=20m paperdesk</string></array>
</dict></plist>
PLIST
        plutil -lint "$temp"
        mv -n "$temp" "$plist"
    fi
    [[ ! -L $plist && $(plutil -extract Label raw -o - "$plist") == "$label" ]] || fail '自启文件冲突，未修改。'
    if [[ $1 == enable ]]; then
        plutil -replace RunAtLoad -bool true "$plist"
        echo '已开启：下次登录自动启动后台，不打开浏览器。'
    else
        plutil -replace RunAtLoad -bool false "$plist"
        echo '已取消下次登录自启，当前任务不受影响。'
    fi
}
main() {
    platform
    local action=${1:-start} state
    [[ ! -L $LIMA_HOME && ! -L $vault ]] || fail '请勿将数据根或知识库改成符号链接。'
    if [[ $action == vault ]]; then
        [[ -f $vault/.paperdesk-vault ]] || fail '请先完成安装，或恢复原知识库。'
        open "$vault"
        return
    fi
    # Per-login temporary lock. Only release the empty directory we just created.
    lock="${TMPDIR:-/tmp}/paperdesk-v4-$UID.lock"
    mkdir -m 700 "$lock" 2>/dev/null || fail '另一个操作正在执行，请等待完成。如发生异常中断，请重启 Mac 后重试。'
    trap 'rmdir "$lock" 2>/dev/null || :' EXIT
    case "$action" in
        enable|disable) autostart "$action"; return ;;
        stop|check)
            [[ -x $ctl && -f $LIMA_HOME/.paperdesk-owner ]] || fail '尚未部署，请双击 PaperDesk.command。'
            state=$(status)
            if [[ $action == stop && $state == Stopped ]]; then echo '已经停止。'; return; fi
            [[ $state == Running ]] || fail "虚拟机未运行（$state）。请先双击 PaperDesk.command。"
            if [[ $action == stop ]]; then
                guest stop
                lima stop "$vm"
                echo '研报台已停止，虚拟机、配置和笔记均已保留。'
            else
                guest check
                verify_port
                echo '本机端口、沙箱和知识库检查通过。'
            fi
            return ;;
        restart) [[ -f $ready && -x $ctl ]] || fail '请先双击 PaperDesk.command 完成安装。' ;;
        start|install) ;;
        *) fail '未知操作。' ;;
    esac
    local component
    for component in core.zip core.sha256 lima.yaml guest.sh; do
        [[ -f $root/$component && ! -L $root/$component ]] || fail '启动包不完整，请重新完整解压。'
    done
    digest=$(cat "$root/core.sha256")
    [[ $digest =~ ^[0-9a-f]{64}$ && $(sha "$root/core.zip") == "$digest" ]] || fail '软件包受损，请重新完整解压。'
    if [[ -e $ready ]]; then
        [[ $(cat "$ready") == "$digest" ]] || fail '本机已安装其他版本。请使用原启动包，不会覆盖已有安装。'
        [[ -f $vault/.paperdesk-vault ]] || fail '未找到原知识库，请恢复原目录。'
    fi
    private_dir "$LIMA_HOME" .paperdesk-owner
    private_dir "$vault" .paperdesk-vault
    install_lima
    boot
    if [[ ! -f $ready ]]; then deploy; fi
    echo '④ 启动服务并确认本机连接…'
    if [[ $action == restart && $state == Running ]]; then
        guest restart "$digest"
    else
        guest start "$digest"
    fi
    verify_port
    open_ui
}
main "$@"
