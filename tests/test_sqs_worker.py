from app.config import Settings


def test_worker_defaults_to_database():
    assert Settings(_env_file=None).chat_worker_mode == "db"
