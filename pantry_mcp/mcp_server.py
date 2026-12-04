"""Istanza MCPServer condivisa: i moduli `tools` dei domini vi registrano i tool.

Usa ``mcp`` 2.x, dove ``FastMCP`` v1 è diventato ``MCPServer`` (modulo
``mcp.server.mcpserver``); ``.tool()`` e ``.streamable_http_app()`` hanno la
stessa firma della v1.
"""

from mcp.server.mcpserver import MCPServer

_SERVER_INSTRUCTIONS = """\
Personal pantry and nutrition server, multi-user.

Pantry tools read and update the household inventory stored in restrackit-core
(products, purchases, consumption, moves, deletes). Nutrition tools keep
per-user health data in DynamoDB: foods saved with per-100 g values, logged
meals, weight and daily goals. The two domains are separate: nutrition tools
never touch the pantry or restrackit-core.

Cookidoo tools (cookidoo_*) search and read Thermomix recipes with the
user's own linked Cookidoo account and can create or edit that user's custom
recipes and its weekly planner; they never touch the pantry. Always show a recipe to the user and get
explicit approval before cookidoo_create_recipe, cookidoo_update_recipe or
cookidoo_plan_recipes.

Typical workflows:
- Groceries: add_purchase per item, reusing existing product names.
- Pantry questions: get_pantry_status shows quantities, locations and expiry;
  check what is about to expire before planning meals.
- Consumption: record_consumption draws from open batches, oldest first.
- Logging food: search_open_food_facts first, show the candidates to the user,
  then set_product_nutrition with the confirmed values, then log_meal with
  grams. Always reuse the same request_id when retrying the same meal.
- Cooking: cookidoo_search_recipes with ingredients from get_pantry_status,
  then cookidoo_get_recipe for the chosen ID.
- Free-text meals: log_meal with description and totals.

Rules: dates are YYYY-MM-DD in Europe/Rome, omit for today; never invent
nutrition values; delete_meal and other destructive deletions only after
explicit user confirmation; never ask for or pass user/sub/store parameters —
identity always comes from the logged-in user's token.
"""

mcp = MCPServer("restrackit-pantry-mcp", instructions=_SERVER_INSTRUCTIONS)
