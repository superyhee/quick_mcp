from app.config import get_timeout, load_config

if __name__ == "__main__":
    print(get_timeout(load_config("config.json")))
