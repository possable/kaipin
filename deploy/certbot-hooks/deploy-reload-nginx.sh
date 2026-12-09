#!/bin/bash
# certbot deploy hook：证书续期成功后 reload 宝塔 nginx。
# 没有这个钩子，证书文件虽然更新了，nginx 仍会继续下发内存里的旧证书，
# 直到下次重启/reload —— 2026-12 证书过期事故就是没人 reload。
set -e
/www/server/nginx/sbin/nginx -t
/www/server/nginx/sbin/nginx -s reload
