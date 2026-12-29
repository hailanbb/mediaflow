#!/usr/bin/env bash
set -uo pipefail

# ==============================================================================
#  MediaFlow Ubuntu Docker 交互式一键管理面板
#  公开主仓: https://github.com/hailanbb/mediaflow.git (master)
#  安装根目录: /root/docker/mediaflow
# ==============================================================================

BASE_DIR="/root/docker/mediaflow"
SRC_DIR="$BASE_DIR/src"
DATA_DIR="$BASE_DIR/data"
BACKUP_DIR="$DATA_DIR/backups"
ENV_FILE="$BASE_DIR/.env"
COMPOSE_FILE="$BASE_DIR/docker-compose.yml"
SELF_TARGET="$BASE_DIR/mf.sh"
REPO_URL="https://github.com/hailanbb/mediaflow.git"
DEFAULT_BRANCH="master"

# 颜色定义
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m'

info()  { echo -e "${CYAN}[信息]${NC} $*"; }
ok()    { echo -e "${GREEN}[成功]${NC} $*"; }
warn()  { echo -e "${YELLOW}[提示]${NC} $*"; }
err()   { echo -e "${RED}[错误]${NC} $*"; }

pause_key() {
    echo ""
    read -r -p "按回车键返回主菜单..." _ </dev/tty 2>/dev/null || read -r -p "按回车键返回主菜单..." _ || true
}

# 原子覆盖本地 mf.sh，避免覆盖正在执行的旧脚本 inode 导致 seek 错位
atomic_replace_self() {
    local src_file="$1"
    if [ -f "$src_file" ]; then
        local tmp_file="${SELF_TARGET}.tmp.$$"
        cp -f "$src_file" "$tmp_file"
        chmod +x "$tmp_file"
        mv -f "$tmp_file" "$SELF_TARGET"
    fi
}

# 自动安装自身为全局命令 mf
install_shortcut() {
    mkdir -p "$BASE_DIR"
    local current_script
    current_script="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
    if [ "$current_script" != "$SELF_TARGET" ] && [ -f "$current_script" ]; then
        atomic_replace_self "$current_script"
    fi
    if [ -f "$SELF_TARGET" ] && [ "$(id -u)" -eq 0 ]; then
        ln -sf "$SELF_TARGET" /usr/local/bin/mf
    fi
}

# 安全读取 .env 中的键值（避免 source 解析特殊字符出错）
get_env_val() {
    local key="$1"
    local def="${2:-}"
    if [ ! -f "$ENV_FILE" ]; then
        echo "$def"
        return
    fi
    local line
    line="$(grep -E "^${key}=" "$ENV_FILE" | tail -n 1 || true)"
    if [ -z "$line" ]; then
        echo "$def"
        return
    fi
    local val="${line#*=}"
    val="${val%$'\r'}"
    # 去除首尾引号
    val="${val#\"}"
    val="${val%\"}"
    val="${val#\'}"
    val="${val%\'}"
    if [ -z "$val" ]; then
        echo "$def"
    else
        echo "$val"
    fi
}

get_port() {
    get_env_val "MF_PORT" "8080"
}

get_lan_ip() {
    hostname -I 2>/dev/null | awk '{print $1}' || echo "127.0.0.1"
}

is_primary_repo() {
    local origin_url
    origin_url="$(git -C "$SRC_DIR" remote get-url origin 2>/dev/null || true)"
    case "${origin_url,,}" in
        *hailanbb/mediaflow*)
            [ -f "$SRC_DIR/Dockerfile" ] && return 0
            ;;
    esac
    return 1
}

ensure_compose_root_context() {
    if [ -f "$COMPOSE_FILE" ] && grep -qE 'context:[[:space:]]*\./src/mediaflow-docker' "$COMPOSE_FILE" 2>/dev/null; then
        sed -i -E 's|context:[[:space:]]*\./src/mediaflow-docker|context: ./src|g' "$COMPOSE_FILE"
        ok "已自动将 ${COMPOSE_FILE} 构建上下文更新为 ./src"
    fi
}

# 原子迁移旧仓库（如私有 media-tools）至公开主仓 hailanbb/mediaflow
migrate_src_to_primary_repo() {
    local tmp_dir="${SRC_DIR}.new.$$"
    rm -rf "$tmp_dir"
    info "正在从公开主仓拉取最新代码 (${REPO_URL} · ${DEFAULT_BRANCH})..."
    if ! GIT_TERMINAL_PROMPT=0 git clone --branch "$DEFAULT_BRANCH" --single-branch "$REPO_URL" "$tmp_dir"; then
        rm -rf "$tmp_dir"
        err "拉取公开主仓失败，请检查服务器连接 GitHub 是否畅通（原源码与容器均未改动）。"
        return 1
    fi

    if [ -d "$SRC_DIR" ]; then
        local legacy_dir="${SRC_DIR}.legacy_$(date +%Y%m%d_%H%M%S)"
        mv "$SRC_DIR" "$legacy_dir"
        mv "$tmp_dir" "$SRC_DIR"
        rm -rf "$legacy_dir"
    else
        mv "$tmp_dir" "$SRC_DIR"
    fi

    ensure_compose_root_context
    ok "已切换至公开主仓 hailanbb/mediaflow (${DEFAULT_BRANCH})！"
    return 0
}

# 检查并引导安装基础依赖
ensure_deps() {
    local missing=()
    command -v git  >/dev/null 2>&1 || missing+=("git")
    command -v curl >/dev/null 2>&1 || missing+=("curl")

    if [ ${#missing[@]} -gt 0 ]; then
        warn "检测到缺少基础工具: ${missing[*]}"
        read -r -p "是否自动安装 ${missing[*]}？[Y/n]: " ans
        if [[ "${ans:-Y}" =~ ^[Yy]$ ]]; then
            apt-get update && apt-get install -y "${missing[@]}" || { err "安装失败，请检查网络或 apt 源"; return 1; }
        else
            err "缺少必要工具，无法继续。"
            return 1
        fi
    fi

    if ! command -v docker >/dev/null 2>&1; then
        warn "未检测到 Docker 引擎。"
        read -r -p "是否使用官方脚本一键安装 Docker？[Y/n]: " ans
        if [[ "${ans:-Y}" =~ ^[Yy]$ ]]; then
            curl -fsSL https://get.docker.com | sh || { err "Docker 安装失败"; return 1; }
            systemctl enable --now docker >/dev/null 2>&1 || true
            ok "Docker 安装完成！"
        else
            err "请先安装 Docker 后再继续。"
            return 1
        fi
    fi

    if ! docker compose version >/dev/null 2>&1; then
        warn "未检测到 docker compose v2 插件，尝试安装 docker-compose-plugin..."
        apt-get update && apt-get install -y docker-compose-plugin || { err "docker compose 插件安装失败"; return 1; }
    fi
    return 0
}

# 生成顶层 docker-compose.yml（适配主仓根目录 Dockerfile）
write_compose_file() {
    cat > "$COMPOSE_FILE" << 'EOF'
services:
  mediaflow:
    build:
      context: ./src
      dockerfile: Dockerfile
    container_name: mediaflow
    restart: unless-stopped
    ports:
      - "${MF_PORT:-8080}:8080"
    volumes:
      - ./data:/app/data
    env_file:
      - .env
    environment:
      - TZ=Asia/Shanghai
    extra_hosts:
      - "host.docker.internal:host-gateway"
    healthcheck:
      test: ["CMD", "curl", "-sf", "--max-time", "3", "http://localhost:8080/api/system/version"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 10s
EOF
}

# 校验容器内 URL 是否误填 localhost/127.0.0.1
check_localhost_url() {
    local label="$1"
    local url="$2"
    if [[ "$url" =~ ^https?://(127\.0\.0\.1|localhost)(:|/|$) ]]; then
        local fixed="${url/127.0.0.1/host.docker.internal}"
        fixed="${fixed/localhost/host.docker.internal}"
        warn "${label} 填写了本机回环地址 (${url})，在 Docker 容器内将无法访问宿主机服务！" >&2
        read -r -p "是否自动替换为 ${fixed}？[Y/n]: " fix_ans
        if [[ "${fix_ans:-Y}" =~ ^[Yy]$ ]]; then
            echo "$fixed"
            return
        fi
    fi
    echo "$url"
}

# 交互式向导配置 .env
configure_env_wizard() {
    local lan_ip
    lan_ip="$(get_lan_ip)"

    echo ""
    echo -e "${BOLD}========== 交互式参数配置向导 ==========${NC}"
    echo -e "${YELLOW}说明：直接按【回车】将保留括号内的默认值/现有值${NC}"
    echo ""

    local cur_port cur_cd2_url cur_cd2_token cur_mp_url cur_mp_token
    local cur_src cur_arc cur_lib cur_debug
    cur_port="$(get_env_val MF_PORT "8080")"
    cur_cd2_url="$(get_env_val MF_CD2_URL "http://${lan_ip}:19798")"
    cur_cd2_token="$(get_env_val MF_CD2_TOKEN "")"
    cur_mp_url="$(get_env_val MF_MP_URL "http://${lan_ip}:3001")"
    cur_mp_token="$(get_env_val MF_MP_TOKEN "")"
    cur_src="$(get_env_val MF_SOURCE_ROOT "/115/Library_incs/nas")"
    cur_arc="$(get_env_val MF_ARCHIVE_ROOT "/115/Library_incs/nas.finish")"
    cur_lib="$(get_env_val MF_LIBRARY_ROOT "$cur_arc")"
    cur_debug="$(get_env_val MF_DEBUG "false")"

    local v_port v_cd2_url v_cd2_token v_mp_url v_mp_token v_src v_arc v_lib

    read -r -p "1. Web 服务端口 [默认: ${cur_port}]: " v_port
    v_port="${v_port:-$cur_port}"

    read -r -p "2. CloudDrive2 地址 (勿填127.0.0.1) [当前: ${cur_cd2_url}]: " v_cd2_url
    v_cd2_url="${v_cd2_url:-$cur_cd2_url}"
    v_cd2_url="$(check_localhost_url "CloudDrive2 地址" "$v_cd2_url")"

    local mask_cd2="${cur_cd2_token:+已设置(回车保留)}"
    read -r -p "3. CloudDrive2 Token [${mask_cd2:-必填}]: " v_cd2_token
    v_cd2_token="${v_cd2_token:-$cur_cd2_token}"

    read -r -p "4. MoviePilot 地址 (勿填127.0.0.1) [当前: ${cur_mp_url}]: " v_mp_url
    v_mp_url="${v_mp_url:-$cur_mp_url}"
    v_mp_url="$(check_localhost_url "MoviePilot 地址" "$v_mp_url")"

    local mask_mp="${cur_mp_token:+已设置(回车保留)}"
    read -r -p "5. MoviePilot API Key [${mask_mp:-必填}]: " v_mp_token
    v_mp_token="${v_mp_token:-$cur_mp_token}"

    read -r -p "6. 待整理源目录路径 MF_SOURCE_ROOT [当前: ${cur_src}]: " v_src
    v_src="${v_src:-$cur_src}"

    read -r -p "7. 归档目标根路径 MF_ARCHIVE_ROOT [当前: ${cur_arc}]: " v_arc
    v_arc="${v_arc:-$cur_arc}"

    read -r -p "8. Emby成品媒体库根路径 MF_LIBRARY_ROOT (一般直接回车同归档路径) [默认: ${v_arc}]: " v_lib
    v_lib="${v_lib:-$v_arc}"

    # 保留用户手动配置的所有其他扩展环境变量（TMDB/豆瓣/NeoDB/开放API/鉴权/代理等）
    local extra_lines=""
    if [ -f "$ENV_FILE" ]; then
        extra_lines="$(grep -E '^[A-Za-z_][A-Za-z0-9_]*=' "$ENV_FILE" | grep -Ev '^(MF_DEBUG|MF_PORT|MF_DATA_DIR|MF_CD2_URL|MF_CD2_TOKEN|MF_MP_URL|MF_MP_TOKEN|MF_SOURCE_ROOT|MF_ARCHIVE_ROOT|MF_LIBRARY_ROOT)=' || true)"
    fi

    cat > "$ENV_FILE" << EOF
# MediaFlow 环境配置（由交互式向导生成）
MF_DEBUG=${cur_debug}
MF_PORT=${v_port}
MF_DATA_DIR=/app/data
EOF

    if ! printf "%s\n" "$extra_lines" | grep -q '^MF_AUTH_TOKEN='; then
        echo '# MF_AUTH_TOKEN=  # 可选：供脚本调用内部接口的 Bearer 令牌；网页端已内置 admin 登录，日常无需填写' >> "$ENV_FILE"
    fi

    cat >> "$ENV_FILE" << EOF

# CloudDrive2 连接
MF_CD2_URL=${v_cd2_url}
MF_CD2_TOKEN=${v_cd2_token}

# MoviePilot 连接
MF_MP_URL=${v_mp_url}
MF_MP_TOKEN=${v_mp_token}

# 路径映射
MF_SOURCE_ROOT=${v_src}
MF_ARCHIVE_ROOT=${v_arc}
MF_LIBRARY_ROOT=${v_lib}
EOF

    if [ -n "$extra_lines" ]; then
        printf "\n# 其他扩展配置（自动保留）\n%s\n" "$extra_lines" >> "$ENV_FILE"
    fi

    chmod 600 "$ENV_FILE"
    ok "配置已保存至 ${ENV_FILE}"
}

# 等待并验证服务健康状态
wait_and_verify() {
    local port
    port="$(get_port)"
    local lan_ip
    lan_ip="$(get_lan_ip)"

    info "正在等待 MediaFlow 服务就绪..."
    for _ in $(seq 1 15); do
        local ver_json
        ver_json="$(curl -sf --connect-timeout 1 --max-time 2 "http://127.0.0.1:${port}/api/system/version" 2>/dev/null || true)"
        if [ -n "$ver_json" ]; then
            local ver
            ver="$(echo "$ver_json" | sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/v\1/p')"
            ok "MediaFlow 启动成功！"
            echo -e "  ${GREEN}访问地址:${NC} http://${lan_ip}:${port}"
            echo -e "  ${GREEN}当前版本:${NC} ${ver:-$ver_json}"
            return 0
        fi
        sleep 1
    done

    err "服务在 15 秒内未就绪，以下是容器状态与最近 40 行报错日志："
    echo "--------------------------------------------------"
    (cd "$BASE_DIR" && docker compose ps && echo "--- 最近日志 ---" && docker compose logs --tail=40) || true
    echo "--------------------------------------------------"
    return 1
}

# 备份 SQLite 数据库（调用前需确保容器已停止或允许冷备）
backup_db() {
    local tag="${1:-manual}"
    mkdir -p "$BACKUP_DIR"
    if [ ! -f "$DATA_DIR/mediaflow.db" ]; then
        warn "未发现既有数据库文件 (${DATA_DIR}/mediaflow.db)，跳过备份。"
        return 0
    fi
    local stamp
    stamp="$(date +%Y%m%d_%H%M%S)"
    local dst="$BACKUP_DIR/mediaflow_${stamp}_${tag}.db"
    cp "$DATA_DIR/mediaflow.db" "$dst"
    ls -1t "$BACKUP_DIR"/mediaflow_*.db 2>/dev/null | tail -n +8 | xargs -r rm -f
    ok "数据库已备份至: ${dst}（自动保留最近 7 份）"
}

# ==================== 菜单动作 ====================

action_install() {
    ensure_deps || return 1
    mkdir -p "$DATA_DIR" "$BACKUP_DIR"

    if [ -d "$SRC_DIR/.git" ]; then
        if is_primary_repo; then
            warn "检测到主仓源码目录已存在 ($SRC_DIR)，将跳过克隆并同步最新代码..."
            GIT_TERMINAL_PROMPT=0 git -C "$SRC_DIR" fetch origin "$DEFAULT_BRANCH" \
                && git -C "$SRC_DIR" checkout "$DEFAULT_BRANCH" \
                && GIT_TERMINAL_PROMPT=0 git -C "$SRC_DIR" pull --ff-only origin "$DEFAULT_BRANCH" || {
                err "拉取代码失败，请检查网络连接 GitHub 是否畅通。"
                return 1
            }
        else
            warn "检测到旧源码目录 ($SRC_DIR)，将自动切换为公开主仓 ${REPO_URL}..."
            migrate_src_to_primary_repo || return 1
        fi
    else
        migrate_src_to_primary_repo || return 1
    fi

    write_compose_file
    ok "已生成编排文件: ${COMPOSE_FILE}"

    if [ -f "$ENV_FILE" ]; then
        read -r -p "检测到已有 .env 配置文件，是否重新配置？[y/N]: " reconf
        if [[ "${reconf:-N}" =~ ^[Yy]$ ]]; then
            configure_env_wizard
        fi
    else
        configure_env_wizard
    fi

    info "开始构建 Docker 镜像并启动 MediaFlow（首次构建约需 1~2 分钟）..."
    cd "$BASE_DIR" || return 1
    if ! docker compose up -d --build; then
        err "构建或启动失败，请检查上方报错信息。"
        return 1
    fi

    if [ -f "$SRC_DIR/scripts/mf.sh" ]; then
        atomic_replace_self "$SRC_DIR/scripts/mf.sh"
    fi
    install_shortcut
    wait_and_verify
    echo ""
    ok "已创建快捷命令：以后随时在终端输入 ${BOLD}mf${NC} 即可打开本管理面板！"
}

action_upgrade() {
    if [ ! -d "$SRC_DIR/.git" ] || [ ! -f "$COMPOSE_FILE" ]; then
        err "尚未完成首次安装，请先选择 [1] 执行首次安装。"
        return 1
    fi

    local old_rev backup_tag new_rev
    old_rev="$(git -C "$SRC_DIR" rev-parse --short HEAD 2>/dev/null || echo 'unknown')"
    backup_tag="$old_rev"

    # 若当前仍是旧仓库（如私有 media-tools），自动引导平滑切换至公开主仓 hailanbb/mediaflow
    if ! is_primary_repo; then
        local old_origin
        old_origin="$(git -C "$SRC_DIR" remote get-url origin 2>/dev/null || echo '未知仓库')"
        echo ""
        warn "检测到当前源码仍指向旧仓库：${old_origin}"
        info "新版本（v2.6.39+）均发布在公开免密主仓：${REPO_URL}（${DEFAULT_BRANCH} 分支）。"
        info "切换过程完全保留现有数据库 (${DATA_DIR}) 与配置文件 (${ENV_FILE})，无需输入 GitHub 账号密码。"
        warn "升级前请确认网页端没有正在运行的「初检扫描」或「批量清理/归档」任务。"
        read -r -p "确认切换至公开主仓并平滑升级？[Y/n]: " mig_ans
        if [[ ! "${mig_ans:-Y}" =~ ^[Yy]$ ]]; then
            info "已取消切换与升级。"
            return 0
        fi
        migrate_src_to_primary_repo || return 1
        backup_tag="premigrate_${old_rev}"
    else
        cd "$SRC_DIR" || return 1
        # 若之前做过版本回滚处于 detached HEAD，先切回主分支
        local cur_branch
        cur_branch="$(git symbolic-ref --short HEAD 2>/dev/null || echo 'DETACHED')"
        if [ "$cur_branch" != "$DEFAULT_BRANCH" ]; then
            warn "当前源码处于历史回滚状态 ($cur_branch)，将切回 ${DEFAULT_BRANCH} 分支检查最新更新..."
            git checkout "$DEFAULT_BRANCH" || { err "切回 ${DEFAULT_BRANCH} 分支失败"; return 1; }
        fi

        local remote_rev
        info "正在连接 GitHub 公开主仓检查更新..."
        GIT_TERMINAL_PROMPT=0 git fetch origin "$DEFAULT_BRANCH" || {
            err "连接 GitHub 失败，已中止升级（原服务不受影响）。"
            return 1
        }
        remote_rev="$(git rev-parse --short "origin/${DEFAULT_BRANCH}")"

        if [ "$old_rev" = "$remote_rev" ]; then
            ok "当前源码已是最新提交 (${old_rev})！"
            read -r -p "是否仍要强制重新构建镜像并重启？[y/N]: " force_ans
            if [[ ! "${force_ans:-N}" =~ ^[Yy]$ ]]; then
                return 0
            fi
        else
            echo ""
            echo -e "${BOLD}发现新版本更新 (${old_rev} -> ${remote_rev})：${NC}"
            git log --oneline "${old_rev}..origin/${DEFAULT_BRANCH}"
            echo ""
            warn "升级前请确认网页端没有正在运行的「初检扫描」或「批量清理/归档」任务。"
            read -r -p "确认开始平滑升级？[Y/n]: " go_ans
            if [[ ! "${go_ans:-Y}" =~ ^[Yy]$ ]]; then
                info "已取消升级。"
                return 0
            fi
            GIT_TERMINAL_PROMPT=0 git pull --ff-only origin "$DEFAULT_BRANCH" || {
                err "git pull 失败，请检查 $SRC_DIR 是否有本地冲突。"
                return 1
            }
        fi
    fi

    ensure_compose_root_context
    new_rev="$(git -C "$SRC_DIR" rev-parse --short HEAD)"

    # 若主仓同步更新了 scripts/mf.sh，原子刷新本地管理脚本
    if [ -f "$SRC_DIR/scripts/mf.sh" ]; then
        atomic_replace_self "$SRC_DIR/scripts/mf.sh"
    fi

    info "阶段 1/3：预构建新镜像（旧容器持续运行，若失败不中断服务）..."
    cd "$BASE_DIR" || return 1
    if ! docker compose build; then
        err "新镜像构建失败！旧容器仍在正常运行，未受影响。"
        return 1
    fi

    info "阶段 2/3：停服备份数据库并切换至新镜像（中断约 2 秒）..."
    docker compose stop mediaflow >/dev/null 2>&1 || true
    backup_db "$backup_tag"
    if ! docker compose up -d; then
        err "新容器启动失败！"
        return 1
    fi

    info "阶段 3/3：清理悬空旧镜像并验证健康状态..."
    docker image prune -f >/dev/null 2>&1 || true
    wait_and_verify
    ok "版本切换完成: ${old_rev} -> ${new_rev}"
}

action_edit_env() {
    configure_env_wizard
    if [ -f "$COMPOSE_FILE" ]; then
        read -r -p "是否立即应用新配置并重建容器使其生效？[Y/n]: " ans
        if [[ "${ans:-Y}" =~ ^[Yy]$ ]]; then
            cd "$BASE_DIR" || return 1
            docker compose up -d && wait_and_verify
        fi
    fi
}

action_restart() {
    [ -f "$COMPOSE_FILE" ] || { err "尚未安装，请先执行 [1]。"; return 1; }
    cd "$BASE_DIR" || return 1
    info "正在重启 MediaFlow 容器..."
    docker compose restart && wait_and_verify
}

action_stop() {
    [ -f "$COMPOSE_FILE" ] || { err "尚未安装。"; return 1; }
    cd "$BASE_DIR" || return 1
    docker compose stop && ok "MediaFlow 已停止。"
}

action_logs() {
    [ -f "$COMPOSE_FILE" ] || { err "尚未安装。"; return 1; }
    cd "$BASE_DIR" || return 1
    echo ""
    echo "请选择日志查看方式："
    echo "  1. 静态查看最近 100 行日志（推荐排查启动报错，不会闪退）"
    echo "  2. 实时滚动日志（按 Ctrl+C 停止滚动并停留）"
    read -r -p "请选择 [默认 1]: " log_mode
    echo "--------------------------------------------------"
    if [ "${log_mode:-1}" = "2" ]; then
        info "实时日志中，按 Ctrl+C 停止滚动..."
        ( trap 'exit 0' INT; docker compose logs -f --tail=100 ) || true
    else
        docker compose logs --tail=100 || true
    fi
    echo "--------------------------------------------------"
}

action_manual_backup() {
    [ -f "$COMPOSE_FILE" ] || { err "尚未安装。"; return 1; }
    cd "$BASE_DIR" || return 1
    local was_running=0
    if docker compose ps --status running 2>/dev/null | grep -q mediaflow; then
        was_running=1
        info "为确保 SQLite WAL 数据完全落盘，临时暂停服务 2 秒进行冷备..."
        docker compose stop mediaflow >/dev/null 2>&1 || true
    fi
    backup_db "manual"
    if [ "$was_running" -eq 1 ]; then
        docker compose start mediaflow >/dev/null 2>&1 || true
        ok "服务已恢复运行。"
    fi
}

action_rollback() {
    [ -f "$COMPOSE_FILE" ] || { err "尚未安装。"; return 1; }
    mapfile -t backups < <(ls -1t "$BACKUP_DIR"/mediaflow_*.db 2>/dev/null || true)
    if [ ${#backups[@]} -eq 0 ]; then
        warn "暂无可用的历史备份文件 ($BACKUP_DIR)。"
        return 0
    fi

    echo ""
    echo -e "${BOLD}可用的历史数据库备份（按时间倒序）：${NC}"
    local idx=1
    for f in "${backups[@]}"; do
        echo "  ${idx}. $(basename "$f") ($(du -h "$f" | awk '{print $1}'))"
        idx=$((idx + 1))
    done
    echo "  0. 取消"
    echo ""
    read -r -p "请输入要恢复的备份序号: " pick
    if [[ ! "$pick" =~ ^[0-9]+$ ]] || [ "$pick" -eq 0 ] || [ "$pick" -gt ${#backups[@]} ]; then
        info "已取消回滚。"
        return 0
    fi

    local chosen="${backups[$((pick - 1))]}"
    local bname
    bname="$(basename "$chosen" .db)"
    local rev_tag="${bname##*_}"

    warn "即将恢复数据库为: $(basename "$chosen")"
    read -r -p "确认继续？[y/N]: " confirm
    [[ "${confirm:-N}" =~ ^[Yy]$ ]] || { info "已取消。"; return 0; }

    cd "$BASE_DIR" || return 1
    docker compose stop mediaflow >/dev/null 2>&1 || true
    cp "$DATA_DIR/mediaflow.db" "$BACKUP_DIR/mediaflow_$(date +%Y%m%d_%H%M%S)_before_rollback.db" 2>/dev/null || true
    cp -f "$chosen" "$DATA_DIR/mediaflow.db"
    rm -f "$DATA_DIR/mediaflow.db-wal" "$DATA_DIR/mediaflow.db-shm"
    ok "数据库已恢复。"

    if [ "$rev_tag" != "manual" ] && [ "$rev_tag" != "rollback" ] && git -C "$SRC_DIR" cat-file -e "${rev_tag}^{commit}" 2>/dev/null; then
        read -r -p "检测到该备份对应代码提交 ${rev_tag}，是否同时将代码回退至 ${rev_tag} 并重建镜像？[Y/n]: " code_rb
        if [[ "${code_rb:-Y}" =~ ^[Yy]$ ]]; then
            git -C "$SRC_DIR" checkout "$rev_tag"
            docker compose up -d --build && wait_and_verify
            return 0
        fi
    fi

    docker compose up -d && wait_and_verify
}

# 在运行中或已停止的容器环境执行 admin_auth_service 运维命令
run_admin_auth_cli() {
    [ -f "$COMPOSE_FILE" ] || { err "尚未安装 MediaFlow，请先执行 [1]。"; return 1; }
    cd "$BASE_DIR" || return 1
    if docker compose ps --status running 2>/dev/null | grep -q mediaflow; then
        docker compose exec -T mediaflow python -m app.services.admin_auth_service "$@"
    else
        docker compose run --rm --no-deps -T mediaflow python -m app.services.admin_auth_service "$@"
    fi
}

action_reset_password() {
    [ -f "$COMPOSE_FILE" ] || { err "尚未安装，请先执行 [1]。"; return 1; }
    echo ""
    echo -e "${BOLD}========== 管理员 (admin) 登录密码管理 ==========${NC}"
    local st_json
    st_json="$(run_admin_auth_cli status 2>/dev/null || true)"
    if echo "$st_json" | grep -q '"initialized":[[:space:]]*true'; then
        echo -e "  当前状态: ${GREEN}已设置登录密码${NC}（用户名固定为 ${BOLD}admin${NC}）"
    elif [ -n "$st_json" ]; then
        echo -e "  当前状态: ${YELLOW}待首次访问网页设置初始密码${NC}（用户名固定为 ${BOLD}admin${NC}）"
    fi
    echo ""
    echo "  1. 直接设置新的 admin 登录密码（推荐，无需重启容器即刻生效，所有已登录设备自动下线）"
    echo "  2. 重置回「首次打开网页引导设密」状态"
    echo "  0. 取消并返回主菜单"
    echo ""
    local mode
    read -r -p "请选择操作 [0-2，默认 1]: " mode
    mode="${mode:-1}"
    case "$mode" in
        1)
            local pwd1="" pwd2=""
            read -r -s -p "请输入新的 admin 密码（6~128 位，输入时不回显）: " pwd1
            echo ""
            if [ "${#pwd1}" -lt 6 ] || [ "${#pwd1}" -gt 128 ]; then
                err "密码长度需在 6~128 位之间，本次未修改。"
                return 1
            fi
            read -r -s -p "请再次输入新的 admin 密码进行确认: " pwd2
            echo ""
            if [ "$pwd1" != "$pwd2" ]; then
                err "两次输入的密码不一致，本次未修改。"
                return 1
            fi
            if printf '%s\n' "$pwd1" | run_admin_auth_cli set-password --stdin >/dev/null; then
                ok "admin 登录密码已更新并立即生效（所有旧浏览器会话已自动失效）！"
            else
                err "重置密码失败，请确认当前版本支持 admin 登录功能（v2.6.48+）。"
                return 1
            fi
            ;;
        2)
            warn "重置后，下次打开 MediaFlow 网页将进入「设置管理员初始密码」引导页。"
            local cfm
            read -r -p "确认重置为首次设密状态？[y/N]: " cfm
            if [[ "${cfm:-N}" =~ ^[Yy]$ ]]; then
                if run_admin_auth_cli reset-to-setup >/dev/null; then
                    ok "已重置为首次访问设密状态，请尽快打开网页设置新密码。"
                else
                    err "重置失败，请检查容器镜像版本。"
                    return 1
                fi
            else
                info "已取消重置。"
            fi
            ;;
        0)
            info "已取消。"
            ;;
        *)
            warn "无效选项。"
            ;;
    esac
}

action_status() {
    local port lan_ip
    port="$(get_port)"
    lan_ip="$(get_lan_ip)"
    echo ""
    echo -e "${BOLD}========== MediaFlow 运行状态 ==========${NC}"
    echo "  安装目录: $BASE_DIR"
    if [ -d "$SRC_DIR/.git" ]; then
        echo "  源码仓库: $(git -C "$SRC_DIR" remote get-url origin 2>/dev/null || echo '未知')"
        echo "  源码提交: $(git -C "$SRC_DIR" log -1 --oneline 2>/dev/null || echo '未知')"
    else
        echo "  源码状态: 未克隆"
    fi
    if [ -f "$COMPOSE_FILE" ]; then
        cd "$BASE_DIR" && docker compose ps
    fi
    local ver_json
    ver_json="$(curl -sf --connect-timeout 1 --max-time 2 "http://127.0.0.1:${port}/api/system/version" 2>/dev/null || true)"
    if [ -n "$ver_json" ]; then
        echo -e "  接口状态: ${GREEN}🟢 正常${NC}"
        echo -e "  运行版本: ${GREEN}${ver_json}${NC}"
        echo -e "  访问地址: ${CYAN}http://${lan_ip}:${port}${NC}"
        local auth_st_json
        auth_st_json="$(curl -sf --connect-timeout 1 --max-time 2 "http://127.0.0.1:${port}/api/auth/status" 2>/dev/null || true)"
        if echo "$auth_st_json" | grep -q '"initialized":[[:space:]]*true'; then
            echo -e "  登录保护: ${GREEN}🔒 已启用（账号 admin · 已设密）${NC}"
        elif echo "$auth_st_json" | grep -q '"initialized":[[:space:]]*false'; then
            echo -e "  登录保护: ${YELLOW}🔑 待首次打开网页设置 admin 初始密码${NC}"
        fi
        local health_code
        health_code="$(curl -s -o /dev/null -w "%{http_code}" --connect-timeout 2 --max-time 4 "http://127.0.0.1:${port}/api/system/health" 2>/dev/null || echo "000")"
        if [ "$health_code" = "200" ]; then
            local health_json
            health_json="$(curl -sf --connect-timeout 2 --max-time 8 "http://127.0.0.1:${port}/api/system/health" 2>/dev/null || true)"
            [ -n "$health_json" ] && echo "  外部通道: ${health_json}"
        elif [ "$health_code" = "401" ]; then
            echo "  外部通道: 已受 admin 登录保护，请登录网页后在顶栏或「系统配置」查看连通状态"
        else
            warn "外部通道探测不可用 (HTTP ${health_code})"
        fi
    else
        echo -e "  接口状态: ${RED}🔴 未运行或异常${NC}"
    fi
    if [ -d "$DATA_DIR" ]; then
        echo "  数据占用: $(du -sh "$DATA_DIR" 2>/dev/null | awk '{print $1}')"
    fi
}

# 获取顶部状态栏摘要
render_banner() {
    clear 2>/dev/null || true
    local port status_str ver_str
    port="$(get_port)"
    local ver_json
    ver_json="$(curl -sf --connect-timeout 1 --max-time 1 "http://127.0.0.1:${port}/api/system/version" 2>/dev/null || true)"
    if [ -n "$ver_json" ]; then
        status_str="${GREEN}🟢 运行中${NC}"
        ver_str="$(echo "$ver_json" | sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/v\1/p')"
        ver_str="${ver_str:-运行中}"
    elif [ -f "$COMPOSE_FILE" ]; then
        status_str="${RED}🔴 已停止${NC}"
        ver_str="未启动"
    else
        status_str="${YELLOW}⚪ 未安装${NC}"
        ver_str="-"
    fi

    echo -e "${CYAN}========================================================${NC}"
    echo -e "  ${BOLD}🎬 MediaFlow Ubuntu 一键管理面板${NC}"
    echo -e "  路径: ${BASE_DIR}"
    echo -e "  状态: ${status_str} | 版本: ${BOLD}${ver_str}${NC} | 端口: ${port}"
    echo -e "${CYAN}========================================================${NC}"
    echo "   1. 🚀 首次安装 / 一键部署（拉取代码 + 引导配置 + 启动）"
    echo "   2. ⬆️  一键安全升级（预构建 + 自动备库 + 2秒平滑切换）"
    echo "   3. ⚙️  修改配置参数（交互式修改 .env 并自动生效）"
    echo "   4. 🔄 重启服务"
    echo "   5. ⏹️  停止服务"
    echo "   6. 📋 查看实时日志（按 Ctrl+C 返回菜单）"
    echo "   7. 💾 手动备份数据库"
    echo "   8. ⏪ 回滚到历史备份版本"
    echo "   9. 🔍 查看详细状态与访问地址"
    echo "  10. 🔑 重置 admin 登录密码"
    echo "   0. 🚪 退出"
    echo -e "${CYAN}========================================================${NC}"
}

main() {
    install_shortcut
    if [ -f "$COMPOSE_FILE" ] && grep -q '/api/system/health' "$COMPOSE_FILE" 2>/dev/null; then
        sed -i 's|/api/system/health|/api/system/version|g' "$COMPOSE_FILE" 2>/dev/null || true
    fi
    while true; do
        render_banner
        read -r -p "请输入选项数字 [0-10]: " choice
        case "$choice" in
            1) action_install; pause_key ;;
            2) action_upgrade; pause_key ;;
            3) action_edit_env; pause_key ;;
            4) action_restart; pause_key ;;
            5) action_stop; pause_key ;;
            6) action_logs; pause_key ;;
            7) action_manual_backup; pause_key ;;
            8) action_rollback; pause_key ;;
            9) action_status; pause_key ;;
            10) action_reset_password; pause_key ;;
            0) echo "再见！随时输入 mf 可再次打开面板。"; exit 0 ;;
            *) warn "无效选项，请输入 0~10 之间的数字。"; sleep 1 ;;
        esac
    done
}

main "$@"
