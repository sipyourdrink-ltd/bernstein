## Secret checks share one definition of LLM provider keys and PEM keys

The `pii_scan` merge gate and the janitor secret check now hold `sk-ant-` and `sk-proj-` keys, which they let through unless another rule happened to match. The compaction gate now redacts or refuses a private key under the unlabelled `-----BEGIN PRIVATE KEY-----` header, and the hook redactor removes the two key formats and the whole private key instead of its header line only. A random string with no known prefix or field name is still not detected.
