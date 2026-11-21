from functools import wraps

from worker.db import get_db


def with_services(*service_classes):
    def decorator(func):
        @wraps(func)
        async def wrapper(*args, session=None, **kwargs):
            if session is not None:
                return await execute(func, session, args, kwargs)

            async with get_db() as session:
                return await execute(func, session, args, kwargs)

        async def execute(func, session, args, kwargs):
            services = {}

            for service_class in service_classes:
                name = service_class.__name__.replace("Service", "_service").lower()
                services[name] = service_class(session)

            kwargs.update(services)
            return await func(*args, **kwargs)

        return wrapper

    return decorator
