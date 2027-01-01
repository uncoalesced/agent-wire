# Post-quantum security in agent-wire

A large enough quantum computer would break the public-key cryptography most of the internet uses today (RSA, elliptic curves). Nobody has one yet. The risk that matters now is someone recording encrypted traffic today and decrypting it years later.

This page says what agent-wire does about that, what it can't do, and how to check both yourself. Everything here applies from version 0.2.6. Measurements are from 2027-01-01.

## In short

| Where agent-wire uses cryptography | What protects it | Safe against a quantum computer? |
|---|---|---|
| Key exchange with the sites it reads | X25519MLKEM768, offered first on every connection agent-wire makes itself | Yes, when the site supports it. 37 of the 47 sites we tested do |
| The same, with `WIRE_PQ_ONLY=1` | X25519MLKEM768 or no connection | Yes, always |
| Saved logins on your disk (`vault.enc`) | AES-256-GCM | Yes |
| Enterprise audit log | Ed25519 and ML-DSA-65, both required on every line | Yes |
| OAuth tokens in remote mode | ML-DSA-44, 65 and 87 accepted, next to RSA and elliptic curves | Yes, when your identity provider signs with ML-DSA |
| Alert log, caches, page comparison | SHA-256 | Yes |
| Proof that a website is who it says it is | The site's own certificate | No. See "What is not post-quantum" |
| Signatures on agent-wire's releases | Sigstore, through PyPI | No. See "What is not post-quantum" |

So every key exchange, signature and encryption step that agent-wire controls itself has a post-quantum option, and the ones that are ours alone use it always. We don't say "fully post-quantum", because nothing that reads the public web can honestly say that today: the websites decide half of it.

## What we do

### Connections

Every request agent-wire sends offers **X25519MLKEM768** ([RFC 10024](https://www.rfc-editor.org/rfc/rfc10024.html)) as its first choice. It combines two key exchanges: X25519, which has been studied for decades, and ML-KEM-768, the NIST standard [FIPS 203](https://csrc.nist.gov/pubs/fips/203/final). An attacker has to break both. It is the same one current Chrome, Firefox and Safari use.

If a site doesn't support it, the connection falls back to ordinary X25519, as a browser would.

Up to version 0.2.5, only requests sent with a desktop browser's fingerprint offered it. Plain requests, the most common kind, used X25519 alone.

### Strict mode

Set `WIRE_PQ_ONLY=1` to refuse that fallback. Then:

- agent-wire offers X25519MLKEM768 over TLS 1.3 and nothing else. A site without it gives an error that says why.
- Plain `http://` addresses are upgraded to `https://`.
- The optional headless browser is switched off, because it negotiates its own connections.
- Token counts are estimated if the tokenizer file isn't already on your disk, because another library downloads it.

Some sites will stop working. In our test these had no post-quantum support: `github.com`, `api.github.com`, `screener.in`, `weixin.sogou.com`, `zhihu.com`, `xiaoyuzhoufm.com`, `xueqiu.com` and `zhipin.com`. We couldn't reach `xiaohongshu.com` or `tiktok.com` to check. Sites change, and the answer can differ by region.

Addresses you set up yourself (a SearXNG server, a webhook, a transcription server) may still be plain `http`, for example on localhost. Over `https` strict mode applies to them too.

### Saved logins

Logins you save are encrypted with AES-256-GCM. Quantum computers weaken this kind of encryption far less than public-key cryptography, and NIST puts AES-256 in its highest security category. On Windows the key is protected by DPAPI, which is part of Windows and outside our control. Elsewhere it is a file only your user can read.

### The audit log

Each line of the enterprise audit log carries two signatures: Ed25519 and **ML-DSA-65** ([FIPS 204](https://csrc.nist.gov/pubs/fips/204/final)). `wire audit verify` needs both to be right. Someone who could forge one of them, with a quantum computer or through a flaw found in the newer scheme, still couldn't change a line unnoticed.

The cost is size: about 4.8 KB per line.

### OAuth tokens

With `--oauth-issuer`, remote mode accepts tokens signed with ML-DSA ([RFC 9964](https://www.rfc-editor.org/rfc/rfc9964.html)). The check is tested against the example in that RFC. Few identity providers issue such tokens yet, so RSA and elliptic-curve tokens are still accepted. To allow only ML-DSA, have your provider publish only ML-DSA keys.

With a static `WIRE_TOKEN` no public-key cryptography is involved. Use a long random one, 32 characters or more.

## What is not post-quantum

- **Website certificates.** The key exchange protects what is said. The certificate proves who you are talking to, and public certificates are still signed with RSA or elliptic curves. Breaking that takes a quantum computer at the moment of the attack; it does not expose traffic recorded earlier. Chrome [announced in February 2026](https://blog.google/security/cultivating-a-robust-and-efficient-quantum-safe-https/) that it is working on a replacement. There is nothing for us to switch on yet.
- **Sites without support.** Without strict mode, those connections use ordinary X25519. That includes GitHub, so a GitHub token you configure travels that way.
- **Release signatures.** Releases are signed through PyPI and Sigstore, which use elliptic curves. We found no post-quantum option there.
- **The link to a remote server.** agent-wire doesn't do TLS itself in remote mode; your proxy or tunnel does. Use one that supports X25519MLKEM768 and check it the way shown below.
- **Software we don't run ourselves.** The headless browser and the login window, the local speech model's download, `uv`, the `gh` command and your AI client make their own connections. Recent versions of the major browsers support hybrid key exchange, but we have not tested the headless browser.
- **DNS lookups** are made by your system, usually without any encryption.

## How this fits the standards

- NIST's [IR 8547](https://csrc.nist.gov/pubs/ir/8547/final) (October 2026) deprecates RSA and elliptic curves after 2030 and disallows them after 2035. It allows the two methods used here: hybrid key exchange and dual signatures.
- agent-wire uses the algorithms from FIPS 203 and FIPS 204, through BoringSSL and OpenSSL. It has **not** been certified, and we don't claim FIPS 140 validation. There is no general "post-quantum compliant" certificate for software like this.
- It doesn't meet [CNSA 2.0](https://media.defense.gov/2022/Sep/07/2003071836/-1/-1/0/CSI_CNSA_2.0_FAQ_.PDF), the stricter set for US national security systems, which asks for ML-KEM-1024 and ML-DSA-87.

## Check it yourself

Ask a server what it saw. This makes one connection of each kind agent-wire uses and prints the key exchange the other end reports:

```bash
uvx agent-wire-cli selftest --live --only tls
```

```text
PASS  live/post-quantum key exchange  plain: X25519MLKEM768 · chrome: X25519MLKEM768 · safari: X25519MLKEM768 · chrome_android: X25519MLKEM768
```

See strict mode refuse a site that only has older encryption (run it in a shell where `WIRE_PQ_ONLY=1` is set):

```bash
uvx agent-wire-cli read https://ecc256.badssl.com/
```

Test the sites yourself, from a checkout of this repository:

```bash
uv run python benchmarks/pq_hosts.py
```

Check both signatures on an audit log:

```bash
uvx agent-wire-cli audit verify
```

The code is short. Connections: `tls_options` in `src/agent_wire/engine/http_pool.py`. Audit log: `src/agent_wire/enterprise/audit.py`. Tokens: `src/agent_wire/enterprise/jwt_auth.py`. Tests: `tests/test_post_quantum.py`.

Found a mistake on this page, or a connection that doesn't do what it says? Please report it as described in [SECURITY.md](SECURITY.md).
