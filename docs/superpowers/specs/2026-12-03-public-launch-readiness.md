# Public launch readiness

Based on the released `1fd4c20` build, fix five checklist items in a separate local candidate. Improve text contrast on login and account creation. Publish a homepage description and a branded social image that preview crawlers can read from the initial HTML. Publish `sitemap.xml` and `robots.txt` for canonical public entry pages. Show a useful not-found page and return HTTP 404 for unknown direct requests on Cloudflare Pages.

Keep the API bridge and existing app entry routes, including valid signed-in deep links and compatibility routes. The login and registration forms retain their existing fields and behavior. Privacy, Terms, analytics and cookie controls await their own decisions.
