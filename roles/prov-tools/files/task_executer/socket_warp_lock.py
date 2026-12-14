import os
import sys
import uuid
from contextlib import contextmanager


def connect():
  import psycopg

  return psycopg.connect(
      host=os.environ.get("SOCKET_WARP_LOCK_DB_HOST", "postgres"),
      dbname=os.environ.get("SOCKET_WARP_LOCK_DB_NAME", "admingate_app"),
      user=os.environ.get("SOCKET_WARP_LOCK_DB_USER", "admingate_user"),
      password=os.environ.get("SOCKET_WARP_LOCK_DB_PASSWORD"),
      connect_timeout=10,
      autocommit=True,
  )


def provisioning_port():
  port = int(os.environ.get("SOCKET_WARP_PROV_PORT", "12101"))
  if not 1 <= port <= 65535:
    raise ValueError("Invalid socket-warp provisioning port")
  return port


@contextmanager
def provisioning_lock():
  with connect() as connection:
    port = provisioning_port()
    connection.execute("SELECT pg_advisory_lock(hashtext(%s), %s)", ("idm3-socket-warp", port))
    yield connection.fileno()


def acquire_guard():
  token = str(uuid.uuid4())
  with connect() as connection:
    connection.execute("""
      CREATE TABLE IF NOT EXISTS idm3_socket_warp_provisioning_guard (
        port integer PRIMARY KEY,
        token uuid NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now()
      )
    """)
    result = connection.execute(
      """INSERT INTO idm3_socket_warp_provisioning_guard (port, token)
         VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING port""",
      (provisioning_port(), token),
    )
    if result.fetchone() is None:
      raise RuntimeError("The socket-warp provisioning port requires inspection before reuse.")
  return token


def release_guard(token):
  with connect() as connection:
    result = connection.execute(
      "DELETE FROM idm3_socket_warp_provisioning_guard WHERE port = %s AND token = %s RETURNING port",
      (provisioning_port(), token),
    )
    if result.fetchone() is None:
      raise RuntimeError("The socket-warp provisioning guard is no longer owned by this operation.")


if __name__ == "__main__":
  if sys.argv[1:] == ["acquire"]:
    print(acquire_guard())
  elif len(sys.argv) == 3 and sys.argv[1] == "release":
    release_guard(sys.argv[2])
  else:
    raise SystemExit("usage: socket_warp_lock.py acquire | release TOKEN")
