# Cloudflare changelog relay

This public GitHub Actions repo watches the [Cloudflare developer changelog](https://developers.cloudflare.com/changelog/) RSS feed every 15 minutes and POSTs each new item to a webhook, so a Cursor routine can wake as soon as something is published instead of polling the feed itself. The first run only records current items so existing posts are not flooded out; later runs send at most five new items at a time, oldest first, and only mark an item as seen after a successful (2xx) response. Nothing sensitive is stored in this repository.
