git pull
# yt-dlp goes stale quickly — YouTube and SoundCloud both stop resolving within a few
# months of a release, which is what broke music playback before. Keep it current on
# every deploy.
pip install --quiet --upgrade --break-system-packages -r requirements.txt
pm2 restart bot
