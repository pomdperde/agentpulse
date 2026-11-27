#!/bin/sh
set -e

# 持久卷挂载在 /data，用来放 SQLite 任务历史、网页配置与报告产物
mkdir -p /data/reports

# 首次启动播种离线演示语料（--offline 调试用）
if [ ! -f /data/fixtures.json ] && [ -f /app/seed/fixtures.json ]; then
  cp /app/seed/fixtures.json /data/fixtures.json
fi

# 代码里用 __file__ 定位项目根，data/ 与 reports/ 是写死的绝对路径，
# 这里用软链把它们指向持久卷，保证重新部署后历史任务与报告不丢
rm -rf /app/data /app/reports
ln -sfn /data /app/data
ln -sfn /data/reports /app/reports

exec "$@"
