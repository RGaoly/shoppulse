# 店掌脉商户迭代计划

隔离环境：本机 `127.0.0.1:8011`，数据库 `/tmp/shoppulse-merchant-ui.sqlite`。不使用生产库，不投放，不把密钥写入仓库。

每一轮按这个顺序做：打开页面并操作，记录商户原话，只修已经看见的问题，跑 `tests/`（不含 live_eval，除非这一轮改了模型协议），把证据放进 `docs/iteration/evidence/`，再由下一轮重新走查。

当前不结束。终止条件见 `ACCEPTANCE_CRITERIA.md`。费用熔断是 `.cursor/hooks.json` 的 `loop_limit: 5`，到次数后必须停下来说明还没完成，不能改记成通过。
