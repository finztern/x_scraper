# x_scraper

HAR captures for X (Twitter) GraphQL endpoints used to build the Exorde-oriented parser.

## Useful HAR (keep)

| File | Source | Status |
|------|--------|--------|
| `HAR/1453877367030484992` | Design Sphere community | OK — has `communityTimelineQuery` |
| `HAR/1699807431709041070` | Software Engineering community | OK — has `communityTimelineQuery` |

## Main endpoint found

- `GET https://api.x.com/graphql/P78_SJOXwOx1vcm9KYoSKA/communityTimelineQuery`
- variables: `communityId`, `count`, `cursor`

## Still needed (capture correctly)

Capture **only** Network filter `graphql`, Clear, scroll the feed, then export:

1. Public List timeline (e.g. Crypto Journalists list)
2. User tweets: `https://x.com/<user>`
3. User with replies: `https://x.com/<user>/with_replies`
4. Single viral tweet thread (replies / TweetDetail)

Look for large responses named like `UserTweets`, `ListLatestTweetsTimeline`, `TweetDetail`.

## Do NOT capture

Full page HAR with JS/CSS/images (20–50 MB) — useless for the parser.
