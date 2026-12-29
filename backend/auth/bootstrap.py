"""本地演示初始化器，仅首次生成凭据。不要在生产中运行。"""
import os
import secrets

from dotenv import load_dotenv

from auth.user_repository import DEFAULT_DB, UserRepository


def initialize_accounts(database, credentials):
    if os.getenv("ECHOMIND_ENV", "development") != "development":
        raise SystemExit("仅限本地开发")
    repo = UserRepository(database)
    if database.exists():
        repo.check_ready()
        return False
    accounts = [(f"U00{i}", f"user0{i}", f"用户{i}", secrets.token_urlsafe(18)) for i in (1, 2)]
    credentials.parent.mkdir(parents=True, exist_ok=True)
    with open(credentials, "x", encoding="utf-8", opener=lambda path, flags: os.open(path, flags, 0o600)) as out:
        for _, username, _, password in accounts:
            print(username, password, file=out)
    repo.initialize(accounts)
    return True


def main():
    load_dotenv(DEFAULT_DB.parents[2] / '.env')
    credentials = DEFAULT_DB.parents[1] / "initial-accounts.txt"
    if initialize_accounts(DEFAULT_DB, credentials):
        print("本地一次性初始凭据文件", credentials)
    else:
        print("已有账户库，保留现有账户和密码")


if __name__ == "__main__":
    main()
