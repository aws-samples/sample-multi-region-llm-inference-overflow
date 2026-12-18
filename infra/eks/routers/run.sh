#!/bin/sh
case "${XR_LANG:-python}" in
  python) exec /opt/venv/bin/python3 /app/drive.py ;;
  typescript) exec node /app/drive.mjs ;;
  java) exec java -cp "/app/java/classes:/app/java/drive:/app/java/lib/*" Drive ;;
  *) echo "XR_LANG must be python, typescript or java" >&2; exit 2 ;;
esac
