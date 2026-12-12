#!/bin/bash
# Check the ElevenLabs API key in .elevenlabs_key and make a Burmese v3 test sample.
#   1. account / subscription / character quota
#   2. Burmese voice sample with eleven_v3 -> recap_out/voice_compare/D_elevenlabs_v3.mp3
set -euo pipefail
cd "$(dirname "$0")"
KEYFILE=.elevenlabs_key
[ -s "$KEYFILE" ] || { echo "Put the ElevenLabs API key in $KEYFILE first." >&2; exit 1; }
chmod 600 "$KEYFILE"
KEY=$(tr -d ' \n\r' < "$KEYFILE")
H="xi-api-key: $KEY"

echo "== 1. key / subscription"
curl -s -H "$H" https://api.elevenlabs.io/v1/user/subscription | python3 -c '
import sys, json
d = json.load(sys.stdin)
if "detail" in d:
    print("KEY PROBLEM:", d["detail"]); sys.exit(1)
used, lim = d.get("character_count", 0), d.get("character_limit", 0)
print("tier:", d.get("tier"), " status:", d.get("status"))
print(f"characters used: {used} / {lim}  (left: {lim - used})")
print("one 8-min recap needs ~7,000 characters")
'

echo "== 2. Burmese sample (eleven_v3)"
VOICE=${VOICE_ID:-JBFqnCBsd6RMkjVDRZzb}   # a default premade voice; set VOICE_ID to try another
TEXT=$(python3 - <<'EOF'
import json
t = ("မိဘမဲ့ဂျေဆန်ဟာ ပိုက်ဆံလိုလို့ လက်ဝှေ့ကွင်းမှာ အရှုံးထိုးရင်း ကျော်ကြားသူကို ထိုးသတ်မိတယ်။ "
     "ဒါပေမဲ့ ကံကြမ္မာက မသနားဘူး၊ ဆိုင်မှာ ပိုက်ဆံအိတ်ပျောက်နေပြီ၊ ခိုးသူက ဆဲခဲ့တဲ့ အိမ်မဲ့လူပါလား။ "
     "ရှောင်မေ တစ်ချက်ကြည့်ပြီးတာနဲ့ အကုန်မှတ်မိသွားတယ်။")
print(json.dumps({"text": t, "model_id": "eleven_v3"}))  # no language_code: v3 rejects my/mya but auto-detects Burmese
EOF
)
OUT=recap_out/voice_compare/D_elevenlabs_v3.mp3
mkdir -p recap_out/voice_compare
CODE=$(curl -s -o "$OUT" -w "%{http_code}" -H "$H" -H "Content-Type: application/json" \
       -X POST "https://api.elevenlabs.io/v1/text-to-speech/$VOICE?output_format=mp3_44100_128" -d "$TEXT")
if [ "$CODE" = "200" ]; then
  echo "OK: $OUT ($(du -h "$OUT" | cut -f1))"
else
  echo "TTS failed (HTTP $CODE): $(head -c 400 "$OUT")"; rm -f "$OUT"; exit 1
fi
