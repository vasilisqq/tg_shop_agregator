class ChannelNotFoundError(Exception):
    pass


class NotAChannelError(Exception):
    pass


class AlreadySubscribedError(Exception):
    pass


class TelegramOperationError(Exception):
    pass


class SyncStartError(ValueError):
    pass
