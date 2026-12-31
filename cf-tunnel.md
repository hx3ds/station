# Cloudflare tunnel

A Cloudflare tunnel is up only while `cloudflared` has live connections to the Cloudflare edge. A running process is not enough. If the connector is disconnected, the dash shows the tunnel down and the public hostname returns 530. The local origin can still be healthy.

## What goes wrong

A fake-ip TUN proxy such as Shadowrocket or Clash can take the default route and answer DNS with addresses in `198.18.0.0/15`.

`cloudflared` then reaches names such as `region1.v2.argotunnel.com` through those fake IPs. When the proxy or its packet tunnel restarts, the old QUIC sessions die. `cloudflared` can stay alive with zero edge connections and never recover on its own.

## Check

Replace the hostname and origin with the ones for this tunnel. The metrics port is `20241` unless `cloudflared` was started with another metrics address.

```
curl -sS http://127.0.0.1:20241/ready
curl -sS http://127.0.0.1:20241/metrics | grep ha_connections
curl -sS -o /dev/null -w '%{http_code}\n' https://<hostname>/
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:<origin-port>/
dig +short region1.v2.argotunnel.com A
dig +short region1.v2.argotunnel.com A @1.1.1.1
```

Healthy tunnel: `/ready` is 200 with `readyConnections` greater than 0, `ha_connections` is greater than 0, and the public hostname is not 530.

Broken fake-ip: system DNS returns `198.18.x.x`. Direct DNS returns real Cloudflare edge addresses such as `198.41.192.x`.

## Fake-ip proxy

Keep the proxy in rule or config routing. Send the tunnel domain DIRECT and skip fake-ip for that domain.

Shadowrocket:

1. General → Always Real IP: `*.argotunnel.com`, `argotunnel.com`
2. Rule, at the top: `DOMAIN-SUFFIX`, `argotunnel.com`, `DIRECT`

```
[General]
always-real-ip = *.argotunnel.com, argotunnel.com

[Rule]
DOMAIN-SUFFIX,argotunnel.com,DIRECT
```

Clash-style fake-ip:

```
fake-ip-filter:
  - +.argotunnel.com

rules:
  - DOMAIN-SUFFIX,argotunnel.com,DIRECT
```

Save, then reconnect the proxy. Confirm:

```
dig +short region1.v2.argotunnel.com A
```

The answer should be a real edge address, not `198.18.x.x`.

## Restart the tunnel

Stop the old connector first. A stuck process will not recover just because the proxy is back.

```
pkill -x cloudflared
```

Start `cloudflared` again with the same tunnel credentials. Then recheck `/ready` and the public hostname.

If `/ready` stays 503 after DNS is real, stop `cloudflared` and start it again. Do not leave the old process running.
