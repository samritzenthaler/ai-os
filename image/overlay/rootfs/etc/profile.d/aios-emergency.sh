# AI OS live environment: tell the user how to start the agent from a shell.
if [ -f /etc/aios-live ] && [ -z "${AIOS_CHAT_RUNNING:-}" ]; then
    case "$-" in
        *i*) echo "AI OS emergency shell. Start the agent with: aios chat";;
    esac
fi
