#!/bin/bash
# 启动前把上次的退出状态标记为正常：容器停止时浏览器会被信号终止（数据会先写盘），
# 不标记的话下次启动会弹“恢复页面？”而不自动恢复标签页
D="$HOME/.config/chromium"
[ -f "$D/Default/Preferences" ] && sed -i 's/"exit_type":"[A-Za-z]*"/"exit_type":"Normal"/; s/"exited_cleanly":false/"exited_cleanly":true/' "$D/Default/Preferences"
[ -f "$D/Local State" ] && sed -i 's/"exited_cleanly":false/"exited_cleanly":true/' "$D/Local State"
exit 0
