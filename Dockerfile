FROM python:3.11-alpine

# 国内镜像源：apk 换阿里云（构建机在大陆时提速；海外构建可去掉这行）
RUN sed -i 's/dl-cdn.alpinelinux.org/mirrors.aliyun.com/g' /etc/apk/repositories

# smartmontools: 读 SMART；lm-sensors: 温度；util-linux: lsblk；
# e2fsprogs: df 辅助；docker-cli: docker ps（需挂宿主 docker.sock）
RUN apk add --no-cache smartmontools lm-sensors util-linux e2fsprogs docker-cli

WORKDIR /app
COPY nasdash.py backup.py alerts.py health.py ops.py index.html ./
COPY adapters ./adapters
COPY i18n ./i18n

EXPOSE 8066
VOLUME ["/app/data"]

# 认证：优先读环境变量 NASCARE_AUTH（格式 user:pass，见 docker-compose.yml）；
# 不给则首次启动自动生成随机 Token，打印到容器日志并存 /app/data/auth_token（0600）。
# 容器内必须监听 0.0.0.0，否则端口映射进不来；对外暴露面由 compose 的
# 127.0.0.1 端口映射控制（默认只绑回环，要局域网直连改映射）。
CMD ["python", "-u", "nasdash.py", "--mode", "local", "--port", "8066", "--bind", "0.0.0.0"]
