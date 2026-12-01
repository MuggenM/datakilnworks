#!/bin/bash
# Seed of the kafka profile (runs in the redpanda image): the SCRAM user of redpanda-sasl, a cluster id on every cluster,
# then out/kafka.env.
set -e
rpk security user create dkwci -p dkwci-test-password --mechanism SCRAM-SHA-256 -X admin.hosts=redpanda-sasl:9644 >/dev/null

# test_stream_ops tells two clusters apart by the cluster id in the Kafka metadata (= the cluster_id config value). A fresh
# Redpanda makes one some time after start, and clusters started together can make the SAME one (seen in CI run 46662458530 and
# locally; how is unknown). So: wait for the automatic id (it must not come after ours), then give every cluster its own.
cid() { rpk cluster config get cluster_id -X "admin.hosts=$1:9644" 2>/dev/null || true; }
for b in redpanda redpanda2 redpanda-sasl; do
  for _ in $(seq 30); do [ -n "$(cid "$b")" ] && break; sleep 1; done
  rpk cluster config set cluster_id "dkwci-$b" -X "admin.hosts=$b:9644" >/dev/null
  for _ in $(seq 30); do [ "$(cid "$b")" = "dkwci-$b" ] && break; sleep 1; done
  [ "$(cid "$b")" = "dkwci-$b" ] || { echo "$b did not take its own cluster id (it has '$(cid "$b")')" >&2; exit 1; }
done

cat > /out/kafka.env <<'ENV'
KAFKA=redpanda:9092
KAFKA2=redpanda2:9092
REGISTRY=http://redpanda:8081
SASL_KAFKA=redpanda-sasl:9092
SASL_USER=dkwci
SASL_PASSWORD=dkwci-test-password
ENV
