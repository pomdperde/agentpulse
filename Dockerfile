FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 先装第三方依赖，充分利用镜像层缓存
COPY requirements.txt ./
RUN pip install -r requirements.txt

# 必须用可编辑安装：项目内部通过 __file__ 回溯定位项目根（/app），
# 依赖 src 布局与 web/ 目录同时存在于 /app 下
COPY pyproject.toml ./
COPY src ./src
COPY web ./web
# 预安装构建后端，避免 editable 安装时 build-isolation 重复拉取 PyPI（网络抖动易失败）；
# 随后 --no-build-isolation 直接使用已装的 hatchling，该层无需联网
RUN pip install -i https://pypi.tuna.tsinghua.edu.cn/simple \
        --timeout 60 --retries 10 hatchling editables \
    && pip install --no-build-isolation -e . --no-deps

# 离线演示语料，首次启动由入口脚本播种到持久卷
COPY data/fixtures.json ./seed/fixtures.json

COPY docker-entrypoint.sh /usr/local/bin/agentpulse-entrypoint
RUN chmod +x /usr/local/bin/agentpulse-entrypoint

EXPOSE 8123

ENTRYPOINT ["/usr/local/bin/agentpulse-entrypoint"]
# 必须单进程：任务状态与缓存都在内存中，多 worker 会导致 SSE 进度查不到
# 端口优先取平台注入的 PORT（Zeabur 等 PaaS），本地默认 8123
CMD ["sh", "-c", "python -m agentpulse serve --host 0.0.0.0 --port ${PORT:-8123}"]
