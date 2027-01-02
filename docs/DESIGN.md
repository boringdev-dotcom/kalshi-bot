# Courtside design guide

Someone who has never traded a prediction market should be able to open a game, understand where the line is and what a bet pays, and place it, without reading documentation. Use one idea per screen, plain words and large, legible numbers.

## Principles

1. **One primary thing per screen.** A page has one headline number or one job. Everything else is secondary and looks it.
2. **Say it in words first.** "94% chance", "Pay $300, win $19", "Wins if the final total is under 250.5". Numbers without a sentence next to them are for people who already know what they mean.
3. **Show the line.** Any place a strike appears, the user should be able to see where it sits relative to the score now, the betting line and the projection.
4. **Progressive disclosure.** Model internals (edge, standard deviation, arm keys, exit profiles) live behind "Details" or in Agent → More tools.
5. **Calm.** Flat surfaces, hairline dividers, generous spacing. Orange marks the current selection and primary action. Green signals gains, red marks losses or live-money warnings and amber calls for caution.

## Words

| Say | Not |
|---|---|
| chance | probability, p_under, model p |
| price (94¢) and what it pays | ask, no_ask |
| cushion ("10 points above the line") | buffer |
| the line | reference, FanDuel total_line |
| Paper trading for simulated funds, Practice games for simulated data | sim, paper data |
| Agent | bot, engine |
| Rules | playbook, strategy params |
| "The agent bought…", "passed on…", "sold…" | entered, skipped, exited |
| Under / Over, or `HOU -3.5` / `IND +3.5` (always from `yes_label` / `no_label` / `label`) | YES/NO, side |

Use sentence case and Inter with tabular figures (`num`) for numbers.

## Look and interaction

- Wrap each screen in `page` and group its title and controls in `page-head`. The shared `frame` centres the content at a maximum width of 1220px including padding.
- Use `surface` or `Card` for related content, `inset` for horizontal padding, and dividers for rows within a group. Keep the game cards easy to compare.
- Use `h-page` for a page title, `h-section` for section headings and `hint` for supporting text. Reserve white for headings and key values.
- Use the orange `primary` Button for the main action. Keep supporting actions quiet with `outline`, `ghost` or `text-link`.
- Use a segmented control for a short choice, a select for longer lists and a disclosure for occasional tools or details. Show current limits before opening an editor. Validate related numbers together and save them explicitly.
- Share the order form across sports. Show the outcome, cost, potential profit and risk before submission. Keep price details available. A changed quote or order invalidates the live review.

## Structure

**Markets · Portfolio · Agent · Settings** stays consistent across screens. The header has the current trading mode and Help. The Markets switcher groups NBA games, Player props and Soccer.

| Route | Purpose |
|---|---|
| `/` | NBA overview with portfolio summary, agent status and game cards grouped by state. |
| `/game/:id` | Scoreboard, period and market selection, line and prices. Expand the chart, game notes or agent details as needed. |
| `/timing` | NBA timing windows and the reasoning behind each pick. |
| `/props` | Player prop scanner, lineups, candidates and orders. |
| `/soccer` | Separate soccer account, league filter and matches by state and date. |
| `/soccer/:id` | Score, match period, market type, prices, positions and match details. |
| `/portfolio` | One market filter updates settled P&L, its chart, record, positions and history. The date range changes the chart only. The Markets summary links to `?range=1D` for today’s results since midnight Pacific. Expand the balance row for account history. |
| `/agent` | Agent status, Activity and Chat. More tools opens Analytics, Memory, Learning or Benchmarks. |
| `/settings` | Trading mode, NBA data, agent limits, automation and connections. |
| `/settings?section=agent` | NBA agent decisions and trading rules. |
| `/settings?section=props` | Player prop settings, spending limits and order type. |

Older links to `/brain`, `/analytics`, `/benchmarks` and agent rules redirect to the corresponding screen.

## Phones

- Check every screen at 320px wide. The document should never scroll sideways.
- Below 768px, move the four navigation links to the bottom. Reserve space with `pb-tabbar` and respect the safe area.
- Show the order form beside the markets at 1024px and above. On smaller screens use a dialog, which becomes a bottom sheet below 640px.
- Keep the selected price and any held lines visible when shortening a price list. Preserve access to the full list.
- Aim for 44px touch targets, 16px inputs and visible keyboard focus. No interaction should depend on hover.
