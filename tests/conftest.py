import os


# This file is imported before every test module, including modules that import
# app services at collection time. Never let a test bind SQLAlchemy to the real
# collector database.
os.environ["DATABASE_URL"] = "sqlite:///./test_wechat_requirements.db"
os.environ["LLM_BASE_URL"] = ""
os.environ["LLM_API_KEY"] = ""
# Tests embed their own fake vectors where needed; never load the real local
# model (or any remote endpoint) from the developer's .env.
os.environ["EMBEDDING_PROVIDER"] = "api"
os.environ["EMBEDDING_MODEL"] = ""
os.environ["EMBEDDING_BASE_URL"] = ""
os.environ["OBSIDIAN_ENABLED"] = "false"
os.environ["OBSIDIAN_VAULT_DIR"] = ""
os.environ["DISCUSSION_ROUTE_ENABLED"] = "false"
# 访问门禁：测试环境关闭（空码 = 不启用），门禁专项测试自行启用
os.environ["ACCESS_OPERATOR_CODE"] = ""
os.environ["ACCESS_TRIAL_CODE"] = ""
