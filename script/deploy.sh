#!/bin/bash

# Copyright 2025 Google LLC

# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at

#     https://www.apache.org/licenses/LICENSE-2.0

# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

source $(dirname "$0")/values.sh

SESSION_IDLE_TIMEOUT_SECONDS="${SESSION_IDLE_TIMEOUT_SECONDS:-3300}"

# --- Messaging session store (Firestore) ---
# The collection itself is created automatically on first write. These settings
# are idempotent and can be applied before the collection exists:
#  - TTL policy: Firestore deletes session records after `expire_at`.
#  - Index exemptions: the timestamp fields are never queried; exempting them
#    avoids index hotspots and saves storage.
if [ -n "$SESSIONS_COLLECTION_ID" ]; then
    echo "Configuring Firestore TTL policy and index exemptions for '$SESSIONS_COLLECTION_ID'..."
    gcloud firestore fields ttls update expire_at \
        --collection-group="$SESSIONS_COLLECTION_ID" \
        --enable-ttl \
        --project="$PROJECT_ID" \
        --async --quiet \
        || echo "WARNING: failed to configure the TTL policy on '$SESSIONS_COLLECTION_ID'."
    for FIELD in expire_at last_activity; do
        gcloud firestore indexes fields update "$FIELD" \
            --collection-group="$SESSIONS_COLLECTION_ID" \
            --disable-indexes \
            --project="$PROJECT_ID" \
            --async --quiet \
            || echo "WARNING: failed to exempt '$FIELD' from indexing on '$SESSIONS_COLLECTION_ID'."
    done
else
    echo "WARNING: SESSIONS_COLLECTION_ID is not set; messaging sessions will be kept in memory (not suitable for production)."
fi

gcloud run deploy $SERVICE_NAME \
    --source="." \
    --platform=managed \
    --region=$LOCATION \
    --cpu=1 \
    --memory=1Gi \
    --min-instances=1 \
    --max-instances=10 \
    --no-cpu-throttling \
    --service-account=$SERVICE_ACCOUNT \
    --allow-unauthenticated \
    --project=$PROJECT_ID  \
    --timeout=$TIMEOUT \
    --concurrency=$CONCURRENCY \
    --set-env-vars=PUBLIC_SERVER_HOSTNAME="$PUBLIC_SERVER_HOSTNAME",TWILIO_ACCOUNT_SID="$TWILIO_ACCOUNT_SID",AUTH_TOKEN_SECRET_PATH="$AUTH_TOKEN_SECRET_PATH",NUMBERS_COLLECTION_ID="$NUMBERS_COLLECTION_ID",SESSIONS_COLLECTION_ID="$SESSIONS_COLLECTION_ID",SESSION_IDLE_TIMEOUT_SECONDS="$SESSION_IDLE_TIMEOUT_SECONDS",LOG_LEVEL="${LOG_LEVEL:-INFO}",LOG_CONVERSATION_CONTENT="${LOG_CONVERSATION_CONTENT:-false}",NOISE_SUPPRESSION_LEVEL="${NOISE_SUPPRESSION_LEVEL:-moderate}" \
    --set-secrets=TWILIO_AUTH_TOKEN="$TWILIO_AUTH_TOKEN_PATH" \
    --allow-unauthenticated
