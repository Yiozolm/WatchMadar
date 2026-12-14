#!/usr/bin/env bash
# Fake /apps/rc_util/admin_tools/scripts/user_disk_usage.sh
D="${FAKE_CLUSTER_DATA:?FAKE_CLUSTER_DATA is not set}"
cat "$D/quota.txt"
