import sys
import unittest
from types import SimpleNamespace as Record
from unittest.mock import Mock, patch

from mapper import LoganGoldMapper

mt5 = Record(POSITION_TYPE_BUY=0, POSITION_TYPE_SELL=1, ORDER_TYPE_BUY=0,
             ORDER_TYPE_SELL=1, ORDER_TYPE_BUY_LIMIT=2, ORDER_TYPE_SELL_LIMIT=3,
             ACCOUNT_TRADE_MODE_DEMO=0, ACCOUNT_MARGIN_MODE_RETAIL_HEDGING=2)
with patch.dict(sys.modules, {"MetaTrader5": mt5}):
    from services.logan_gold_service import LoganGoldService, lot_per_leg
    from executor import MT5Executor

BUY = "GOLD BUY 3654-49\nSL 3644\nTP 3660\nTP 3665\nTP 3670\nTP ABIERTO"
SELL = "GOLD SELL 3990-4000 SL 4005 TP 3985 TP 3980 TP 3975 TP 3970"


class FakeExecutor:
    def __init__(self):
        self.positions = {}
        self.pending = {}
        self.sent = []
        self.info = Record(volume_min=.01, volume_max=10, volume_step=.01,
                           spread=10, point=.01, digits=2)
        self.account = Record(balance=1000, currency="EUR")
        self.protect = True

    def get_account_info(self):
        return self.account

    def get_symbol_info(self, symbol):
        return self.info

    def get_tick(self, symbol):
        return self.tick

    def get_positions(self, magic_number):
        return tuple(self.positions.values())

    def get_pending_orders(self, magic_number):
        return tuple(self.pending.values())

    def send_order(self, **kwargs):
        self.sent.append(kwargs)
        order = Record(**kwargs, ticket=len(self.sent), type=kwargs["order_type"],
                       price_open=kwargs["price"], volume_current=kwargs["volume"],
                       volume_initial=kwargs["volume"])
        book = self.positions if order.is_market else self.pending
        book[order.ticket] = order
        return order

    def modify_position(self, ticket, sl, tp):
        if self.protect:
            self.positions[ticket].sl = sl
            self.positions[ticket].tp = tp
        return self.protect

    def modify_pending_order(self, order, price, sl, tp):
        order.price_open, order.price, order.sl, order.tp = price, price, sl, tp
        return True

    def modify_position_sl(self, ticket, sl):
        self.positions[ticket].sl = sl
        return True

    def cancel_pending_order(self, ticket):
        return self.pending.pop(ticket)

    def close_position(self, ticket, volume):
        return self.positions.pop(ticket)


class LoganTests(unittest.TestCase):
    def setUp(self):
        self.ex = FakeExecutor()
        self.bot = LoganGoldService(1, LoganGoldMapper(), self.ex)
        self.bot.logger = Mock()

    def send(self, message, bid=3989, edit=False, mid=None, date=None):
        self.ex.tick = Record(bid=bid, ask=bid+.1)
        self.bot.handle_message(message, edit, message_id=mid, edited_at=date)

    def test_sell(self):
        self.send("Gold sell ya")
        self.assertEqual(len(self.ex.sent), 1)
        self.send(SELL)
        self.assertEqual(self.ex.positions[1].tp, 3970)
        self.assertEqual([(o.price, o.tp) for o in self.ex.pending.values()],
                         [(3990, 3980), (3995, 3975)])
        for o in [*self.ex.positions.values(), *self.ex.pending.values()]:
            self.assertEqual((o.sl, o.volume), (4005, .03))

    def test_buy_abbreviated_open_and_floor(self):
        self.send("GOLD BUY YA", 3655)
        self.send(BUY, 3655)
        self.assertEqual(self.ex.positions[1].tp, 3675)
        self.assertEqual([(o.price, o.tp) for o in self.ex.pending.values()],
                         [(3654, 3665), (3651, 3670)])

    def test_buy_full_range(self):
        self.send("GOLD BUY YA", 4001)
        self.send("GOLD BUY 4000-3990 SL 3985 TP 4005 TP 4010 TP 4015 TP 4020", 4001)
        self.assertEqual([o.price for o in self.ex.pending.values()], [4000, 3995])

    def test_sell_synthetic_and_indexed(self):
        self.send("GOLD SELL YA")
        self.send("GOLD SELL 3990-4000 SL 4005 TP 1 3985 TP2: 3980 TP3 3975 TP ABIERTO")
        self.assertEqual(self.ex.positions[1].tp, 3970)
        self.assertEqual(len(self.ex.pending), 2)

    def test_four_max(self):
        self.send("GOLD SELL YA")
        self.send(SELL + " TP 3965 TP 3960")
        self.assertEqual(len(self.ex.sent), 4)
        self.assertEqual(self.ex.positions[1].tp, 3960)
        self.assertEqual(self.ex.pending[4].price, 4000)
        self.assertEqual(self.ex.pending[4].tp, 3970)

    def test_one_crossed(self):
        self.send("GOLD SELL YA")
        self.send(SELL, 3990)
        self.assertEqual(self.ex.positions[2].price, 3990)
        self.assertEqual(self.ex.pending[3].price, 3995)

    def test_buy_crossed(self):
        self.send("GOLD BUY YA", 3655)
        self.send(BUY, 3650)
        self.assertEqual(len(self.ex.positions), 3)
        self.assertEqual(self.ex.positions[2].price, 3650.1)

    def test_duplicate_and_edit(self):
        self.send("GOLD SELL YA")
        self.send("GOLD SELL YA")
        self.send(SELL)
        self.send(SELL)
        self.send(SELL.replace("4005", "4004"), edit=True)
        self.assertEqual(len(self.ex.sent), 3)
        self.assertEqual(self.ex.positions[1].sl, 4004)

    def test_be(self):
        for text in ("TP 2 HIT +140 PIPS", "TP2 HIT", "Muevo SL a BE",
                     "Ya tengo las entradas en BE y las primeras cerradas"):
            with self.subTest(text=text):
                self.setUp()
                self.send("GOLD SELL YA")
                self.send(SELL, 3992)
                self.send(text, 3980)
                self.assertFalse(self.ex.pending)
                for pos in self.ex.positions.values():
                    self.assertAlmostEqual(pos.sl, pos.price_open - .2)

    def test_chat(self):
        for text in ("Ese sell ha ido perfecto", "No hacer buy ya", "TP 1 HIT",
                     "Beneficios", "En TP1 muevo SL a BE", "Todavia no movemos a BE"):
            self.assertIsNone(self.bot.mapper.map_message(text))

    def test_lot_table(self):
        for balance, expected in [(199,0),(200,.01),(400,.02),(700,.03),(1000,.03),
                                  (2000,.04),(3000,.05),(4000,.06),(5000,.08),
                                  (10000,.16),(200000,0)]:
            self.assertEqual(lot_per_leg(balance, self.ex.info), expected)
        self.ex.info.volume_step = .02
        self.assertEqual(lot_per_leg(1000, self.ex.info), .02)

    def test_unsupported_currency(self):
        self.ex.account.currency = "USD"
        self.send("GOLD SELL YA")
        self.assertFalse(self.ex.sent)

    def test_ftmo_reference_does_not_change_balance(self):
        self.ex.account.balance = 10000
        self.open_sell()
        self.assertEqual([o["volume"] for o in self.ex.sent], [.03, .03, .03])
        self.assertEqual(self.ex.account.balance, 10000)

    def test_reference_cannot_inflate_smaller_balance(self):
        self.ex.account.balance = 400
        self.send("GOLD SELL YA")
        self.assertEqual(self.ex.sent[0]["volume"], .02)

    def test_reference_configuration(self):
        self.ex.account.balance = 10000
        self.bot = LoganGoldService(1, LoganGoldMapper(), self.ex, reference_capital=2000)
        self.send("GOLD SELL YA")
        self.assertEqual(self.ex.sent[0]["volume"], .04)
        for value in (0, 10001, float("nan")):
            with self.assertRaises(ValueError):
                LoganGoldService(1, LoganGoldMapper(), self.ex, reference_capital=value)

    def test_failed_protection(self):
        self.send("GOLD SELL YA")
        self.ex.protect = False
        self.send(SELL)
        self.assertEqual(len(self.ex.sent), 1)

    def test_sl_already_crossed(self):
        self.send("GOLD SELL YA")
        self.send(SELL, 4004.95)
        self.assertFalse(self.ex.positions)
        self.assertEqual(len(self.ex.sent), 1)

    def test_executor_filters(self):
        adapter = MT5Executor(1, "", "demo")
        items = (Record(magic=1), Record(magic=2))
        with patch.object(mt5, "positions_get", return_value=items, create=True):
            self.assertEqual(adapter.get_positions(1), items[:1])
        with patch.object(mt5, "orders_get", return_value=items, create=True):
            self.assertEqual(adapter.get_pending_orders(2), items[1:])

    def test_non_demo_blocked(self):
        adapter = MT5Executor(1, "", "demo")
        adapter.get_account_info = Mock(return_value=Record(login=1, server="demo", trade_mode=2))
        with self.assertLogs("executor", level="ERROR"):
            self.assertIsNone(adapter._send({}))

    def test_exact_five_buy(self):
        self.send("GOLD BUY YA", 3655)
        self.send(BUY.replace("TP ABIERTO", "TP 3675 TP 3680"), 3655)
        self.assertEqual(self.ex.positions[1].tp, 3680)
        self.assertEqual([(o.price, o.tp) for o in self.ex.pending.values()],
                         [(3654, 3665), (3651, 3670), (3649, 3675)])

    def test_original_sell_range(self):
        self.send("GOLD SELL YA", 3594)
        self.send("GOLD SELL 3595-3600 SL 3605 TP 3590 TP 3587 TP 3585 TP 3580 TP ABIERTO", 3594)
        self.assertEqual(self.ex.positions[1].tp, 3580)
        self.assertEqual([(o.price, o.tp) for o in self.ex.pending.values()],
                         [(3595, 3587), (3597, 3585)])

    def test_wrong_direction_and_missing_ya(self):
        self.send(SELL)
        self.assertFalse(self.ex.sent)
        self.send("GOLD SELL YA")
        self.send(BUY)
        self.assertEqual(len(self.ex.sent), 1)
        self.assertEqual(self.ex.positions[1].tp, 0)

    def test_partial_parameters_protect_only(self):
        self.send("GOLD SELL YA")
        self.send("GOLD SELL 3990-4000 SL 4005 TP 3985")
        self.assertEqual(self.ex.positions[1].sl, 4005)
        self.assertFalse(self.ex.pending)

    def open_sell(self):
        self.send("GOLD SELL YA", mid=10)
        self.send(SELL, mid=11)

    def test_edit_all_fields(self):
        self.open_sell()
        revised = "GOLD SELL 3992-4000 SL 4004 TP 3985 TP 3979 TP 3974 TP 3969"
        self.send(revised, edit=True, mid=11, date=2)
        self.assertEqual((self.ex.positions[1].sl, self.ex.positions[1].tp), (4004, 3969))
        self.assertEqual([(o.ticket, o.price_open, o.sl, o.tp) for o in self.ex.pending.values()],
                         [(2, 3992, 4004, 3979), (3, 3996, 4004, 3974)])
        self.ex.modify_pending_order = Mock()
        self.ex.modify_position = Mock()
        self.send(revised, edit=True, mid=11, date=2)
        self.send(SELL, edit=True, mid=11, date=1)
        self.send(SELL, edit=True, mid=9, date=3)
        self.ex.modify_pending_order.assert_not_called()
        self.ex.modify_position.assert_not_called()
        self.assertEqual(len(self.ex.sent), 3)

    def test_edit_after_fill(self):
        self.open_sell()
        order = self.ex.pending.pop(2)
        order.type = 1
        self.ex.positions[2] = order
        self.send(SELL.replace("3990", "3992").replace("3980", "3979"), edit=True, mid=11)
        self.assertEqual((order.price_open, order.tp), (3990, 3979))
        self.assertEqual(len(self.ex.sent), 3)

    def test_edit_crossed_pending(self):
        self.open_sell()
        self.send(SELL.replace("3990", "3988"), edit=True, mid=11)
        self.assertNotIn(2, self.ex.pending)
        self.assertEqual(self.ex.positions[4].price_open, 3989)
        self.assertEqual(self.ex.positions[4].volume, .03)
        self.assertEqual(len(self.ex.positions)+len(self.ex.pending), 3)

    def test_edit_cancel_rejected(self):
        self.open_sell()
        self.ex.cancel_pending_order = Mock(return_value=False)
        self.send(SELL.replace("3990", "3988"), edit=True, mid=11)
        self.assertEqual(len(self.ex.sent), 3)

    def test_edit_after_be(self):
        self.open_sell()
        self.send("TP2 HIT", bid=3980, mid=12)
        self.send(SELL.replace("3970", "3969")+" TP 3960", bid=3980, edit=True, mid=11)
        self.assertEqual(self.ex.positions[1].tp, 3960)
        self.assertAlmostEqual(self.ex.positions[1].sl, 3988.8)
        self.assertFalse(self.ex.pending)
        self.assertEqual(len(self.ex.sent), 3)

    def test_edit_target_count(self):
        self.open_sell()
        self.send(SELL+" TP 3965", edit=True, mid=11)
        self.assertEqual(self.ex.pending[4].tp, 3970)
        self.send(SELL, edit=True, mid=11)
        self.assertNotIn(4, self.ex.pending)
        self.assertEqual(self.ex.positions[1].tp, 3970)

    def test_buy_edit(self):
        self.send("GOLD BUY YA", 3655, mid=20)
        self.send(BUY, 3655, mid=21)
        self.send(BUY.replace("3654-49", "3653-47").replace("3670", "3671"),
                  3655, edit=True, mid=21)
        self.assertEqual(self.ex.positions[1].tp, 3677)
        self.assertEqual([o.price_open for o in self.ex.pending.values()], [3653,3650])

    def test_edit_ya_to_full_block(self):
        self.send("GOLD SELL YA", mid=10)
        self.send(SELL, edit=True, mid=10)
        self.assertEqual(len(self.ex.sent), 3)

    def test_complete_partial_block_by_edit(self):
        self.send("GOLD SELL YA", mid=10)
        self.send("GOLD SELL 3990-4000 SL 4005", mid=11)
        self.send(SELL, edit=True, mid=11)
        self.assertEqual(len(self.ex.sent), 3)

    def test_edit_draft_missing_sl(self):
        self.send("GOLD SELL YA", mid=10)
        self.send("GOLD SELL 3990-4000", mid=11)
        self.assertEqual(len(self.ex.sent), 1)
        self.send(SELL, edit=True, mid=11)
        self.assertEqual(self.ex.positions[1].sl, 4005)
        self.assertEqual(len(self.ex.sent), 3)

    def test_modify_pending_request(self):
        adapter = MT5Executor(1, "", "demo")
        adapter._send = Mock(return_value=Record(retcode=10009))
        order = Record(ticket=22, type_time=0, time_expiration=0)
        with patch.object(mt5, "TRADE_ACTION_MODIFY", 7, create=True), patch.object(
                mt5, "TRADE_RETCODE_DONE", 10009, create=True):
            self.assertTrue(adapter.modify_pending_order(order, 3992, 4004, 3980))
            adapter._send.assert_called_once_with(dict(action=7, order=22, price=3992,
                                                       sl=4004, tp=3980, type_time=0, expiration=0))

    def test_explicit_edit_can_widen_stop(self):
        self.open_sell()
        self.send(SELL.replace("4005", "4007"), edit=True, mid=11)
        for item in [*self.ex.positions.values(), *self.ex.pending.values()]:
            self.assertEqual(item.sl, 4007)

    def test_logan_widens_buy_and_tp_edit_preserves_it(self):
        block = "GOLD BUY 3672.5-3668 SL 3662 TP 3676 TP 3680 TP 3682"
        self.send("GOLD BUY YA", 3673, mid=1)
        self.send(block, 3673, mid=2)
        self.send("MOVEMOS SL A 60 para estar por debajo del ultimo low", 3673, mid=3)
        self.assertEqual(self.ex.positions[1].sl, 3660)
        self.send(block.replace("3682", "3683"), 3673, edit=True, mid=2)
        for item in [*self.ex.positions.values(), *self.ex.pending.values()]:
            self.assertEqual(item.sl, 3660)
        self.assertEqual(self.ex.positions[1].tp, 3686)

    def test_explicit_sl_after_be(self):
        self.open_sell()
        self.send("TP2 HIT", bid=3980, mid=12)
        self.send("Muevo el SL a 4002", bid=3980, mid=13)
        self.assertEqual(self.ex.positions[1].sl, 4002)
        self.assertFalse(self.ex.pending)

    def test_typo_and_negation(self):
        self.open_sell()
        for text in ("No movemos SL a 4007", "MOVEMOS SL A 4105"):
            self.send(text, mid=12)
            self.assertEqual(self.ex.positions[1].sl, 4005)
