from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error, VerifyMismatchError

from openctopus_server.cpu_pool import run_cpu

# parallelism=1 prevents argon2-cffi from spawning 4 native C pthreads per call.
_hasher = PasswordHasher(parallelism=1)


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, hashed: str) -> bool:
    try:
        return _hasher.verify(hashed, password)
    except (VerifyMismatchError, Argon2Error):
        return False


async def hash_password_async(password: str) -> str:
    return await run_cpu(hash_password, password)


async def verify_password_async(password: str, hashed: str) -> bool:
    return await run_cpu(verify_password, password, hashed)
