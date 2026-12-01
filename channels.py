def post_link(channel_id, username, message_id):
    if username:
        return f"https://t.me/{username}/{message_id}"
    # t.me links use the MTProto ID rather than the Bot API chat ID.
    return f"https://t.me/c/{-channel_id - 1_000_000_000_000}/{message_id}"
