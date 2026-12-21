# demo.sh 和 down.sh 共用。compose 文件里必填的变量，只有 up 时才需要真值；这里给占位，避免每条命令都警告
export DOCKER_GID="${DOCKER_GID:-0}" SANDBOX_IMAGE="${SANDBOX_IMAGE:-unused}" ROVE_COMMAND="${ROVE_COMMAND:-[]}"
