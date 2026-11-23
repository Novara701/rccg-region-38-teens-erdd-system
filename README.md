# Digging Deep Q&A (R38 Teens)

Local (Termux, uses a SQLite file, no Neon needed):
    pip install flask
    ADMIN_PASSWORD="your-password" python app.py

Hosted (Vercel + Neon): set these environment variables
    DATABASE_URL         Neon connection string (postgresql://...)
    ADMIN_PASSWORD       coordinator password
    SECRET_KEY           long random text
    TELEGRAM_BOT_TOKEN   from @BotFather
    TELEGRAM_CHAT_ID     your chat id (several ids separated by commas)
    TZ_OFFSET_HOURS      1

Static files (css, logos) live in public/.
