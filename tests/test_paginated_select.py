from axitools.cogs._paginated_select import _Pager


def test_pagination_splits_options_into_pages():
    options = [(str(i), f"item {i}") for i in range(60)]
    pager = _Pager(options, page_size=25)
    assert pager.page_count == 3
    assert len(pager.current_options()) == 25
    pager.next_page()
    assert pager.current_index == 1
    pager.next_page(); pager.next_page()  # clamps at last page
    assert pager.current_index == 2
    assert len(pager.current_options()) == 10


# -- regression: our items must not clobber discord.py's Item._parent --------
#
# discord.py 2.6+ stores an item's container in ``Item._parent`` and, on every
# interaction, runs ``item._run_checks()`` which calls ``_parent._run_checks()``.
# Our select/buttons used to keep the owning view in ``self._parent``, so every
# pick raised ``AttributeError: 'PaginatedSelectView' object has no attribute
# '_run_checks'`` in production.

from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from axitools.cogs._paginated_select import PaginatedSelectView


def _multi_page_view(on_select=None):
    return PaginatedSelectView(
        options=[(str(i), f"item {i}") for i in range(60)],
        on_select=on_select or (lambda value, interaction: None),
    )


def _interaction():
    interaction = MagicMock(spec=discord.Interaction)
    interaction.response = MagicMock()
    interaction.response.edit_message = AsyncMock()
    interaction.response.defer = AsyncMock()
    return interaction


def test_items_do_not_store_the_view_in_discord_parent_slot():
    view = _multi_page_view()
    assert len(view.children) == 3  # select + previous + next
    for item in view.children:
        assert not isinstance(getattr(item, "_parent", None), discord.ui.View), item


@pytest.mark.asyncio
async def test_item_checks_run_without_attribute_error():
    view = _multi_page_view()
    for item in view.children:
        run_checks = getattr(item, "_run_checks", None)
        if run_checks is None:  # discord.py < 2.6 has no per-item checks
            pytest.skip("discord.py has no Item._run_checks")
        assert await run_checks(_interaction()) is True


@pytest.mark.asyncio
async def test_select_callback_reaches_on_select():
    picked = []
    view = _multi_page_view(lambda value, interaction: picked.append(value))
    select = view._select
    select._values = ["7"]  # discord.py stores resolved values internally
    await select.callback(_interaction())
    assert picked == ["7"]


@pytest.mark.asyncio
async def test_page_buttons_change_page():
    view = _multi_page_view()
    interaction = _interaction()
    await view._next_button.callback(interaction)
    assert view.current_index == 1
    interaction.response.edit_message.assert_awaited_once_with(view=view)
    await view._previous_button.callback(_interaction())
    assert view.current_index == 0
