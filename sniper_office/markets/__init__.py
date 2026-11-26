"""The markets plug-in: paper-only prediction-market, perps, stocks and news lanes for a seat. Name it in a seat config:

    "plugins": ["sniper_office.markets"], "tool_groups": ["polymarket", "perps", "stocks", "news"]      # any of the four

Host processes (not seats): `python3 -m sniper_office.markets.{polymarket,perps,stocks,news,sports,intel_hl,books} --config X.json [--once]`. Config keys and tables are in docs/MARKETS.md.
Paper only: no venue key, no order to any venue, no signing."""


def register(host):
    from . import api, operator_notes, tools as T, wakes as WK      # imported here so `python3 -m sniper_office.markets.<process>` does not import its own module first
    from ..services import replay_tools
    from . import strategies

    for group, name, description, properties, required, handler in T.TOOLS:
        if name.endswith("_strategy_register"):
            properties = dict(properties, backtest_id={"type": "string"})
            handler = T.guarded(strategies.seat_registration(group))
        host.add_tool(name, description, properties, required, handler, group=group)
    for name, description, properties, required, handler in replay_tools.TOOLS:
        host.add_tool(name, description, properties, required, handler, group="office")
    host.operator_note_source = operator_notes.for_wake
    host.add_tool("all_hands", "Read the latest authenticated dashboard broadcast addressed to your seat. Pass its id as before_id to read the previous one.",
                  {"before_id": {"type": "integer"}}, [], operator_notes.all_hands, group="office")
    WK.register(host)
    api.register_panels(host)
