import os

# 测试环境使用明确的 test 标识，避免误触发生产环境的 ALLOWED_HOSTS 强制校验
os.environ.setdefault('ENVIRONMENT', 'test')
os.environ.setdefault('ALLOWED_HOSTS', 'testserver,localhost,127.0.0.1')

from .settings import *

DATABASES = {
    "default": {
        "ENGINE": "config.sqlite_test_backend",
        "NAME": ":memory:",
    }
}

# 测试默认不调用真实模型；需要覆盖 LLM 兜底的用例自行 override_settings。
QUERY_ROUTER_LLM_ENABLED = False

# 答案缓存依赖跨请求共享存储，测试用例需要确定性，默认关闭
ANSWER_CACHE_ENABLED = False
