''' the Telegram channel: who gets answered, and that a reply always arrives

No network: the bot and the agent are fakes. The traps are a stranger getting any
response at all, an HTML rejection losing the reply, and a store failure leaving
the operator with silence.
'''

import asyncio
import unittest
from types import SimpleNamespace

from telegram.error import BadRequest

from shelly.channels import telegram as channel_module
from shelly.channels.telegram import Channel, send
from shelly.core.tools import Ask, Registry

OPERATOR = 1111
STRANGER = 9999


class FakeBot:

    def __init__(self, reject_html=False):
        self.sent = []
        self.actions = []
        self.reject_html = reject_html

    async def send_message(self, chat_id, text, parse_mode=None):
        if parse_mode and self.reject_html:
            raise BadRequest("Can't parse entities")
        self.sent.append((chat_id, text, parse_mode))

    async def send_chat_action(self, chat_id, action):
        self.actions.append(chat_id)


class FakeAgent:

    def __init__(self, answer='hello', error=None):
        self.answer, self.error = answer, error
        self.seen = []
        self.resets = []

    async def reset(self, chat_id):
        self.resets.append(chat_id)

    async def reply(self, chat_id, text):
        self.seen.append((chat_id, text))
        await asyncio.sleep(0)
        if self.error:
            raise self.error
        return self.answer


def update(chat_id, text='hi'):
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_user=SimpleNamespace(id=chat_id),
        message=SimpleNamespace(text=text),
    )


def run(coroutine):
    return asyncio.run(coroutine)


class Allowlist(unittest.TestCase):

    def setUp(self):
        self.agent, self.bot = FakeAgent(), FakeBot()
        self.channel = Channel(self.agent, frozenset({OPERATOR}))
        self.context = SimpleNamespace(bot=self.bot)

    def test_a_stranger_gets_nothing_at_all(self):
        with self.assertLogs(channel_module.log, level='WARNING'):
            run(self.channel.on_text(update(STRANGER), self.context))
            run(self.channel.on_start(update(STRANGER), self.context))
            run(self.channel.on_other(update(STRANGER), self.context))

        self.assertEqual(self.agent.seen, [])
        self.assertEqual(self.bot.sent, [])
        self.assertEqual(self.bot.actions, [], 'not even "typing..."')

    def test_the_operator_is_answered(self):
        run(self.channel.on_text(update(OPERATOR, 'hey'), self.context))

        self.assertEqual(self.agent.seen, [(OPERATOR, 'hey')])
        self.assertEqual(self.bot.sent, [(OPERATOR, 'hello', 'HTML')])
        self.assertEqual(self.bot.actions, [OPERATOR])

    def test_non_text_gets_a_polite_no(self):
        run(self.channel.on_other(update(OPERATOR), self.context))

        self.assertEqual(self.bot.sent[0][1], channel_module.TEXT_ONLY)
        self.assertEqual(self.agent.seen, [])

    def test_a_failed_turn_still_answers(self):
        self.channel.agent = FakeAgent(error=RuntimeError('mongo down'))

        with self.assertLogs(channel_module.log, level='ERROR'):
            run(self.channel.on_text(update(OPERATOR), self.context))

        self.assertEqual(self.bot.sent[0][1], channel_module.BROKEN)


class FakeStatus:

    async def report(self, chat_id):
        return f'**Up** for chat {chat_id}'


class Commands(unittest.TestCase):

    def setUp(self):
        self.agent, self.bot = FakeAgent(), FakeBot()
        self.channel = Channel(self.agent, frozenset({OPERATOR}), FakeStatus())
        self.context = SimpleNamespace(bot=self.bot)

    def test_reset_resets_and_says_so(self):
        run(self.channel.on_reset(update(OPERATOR), self.context))

        self.assertEqual(self.agent.resets, [OPERATOR])
        self.assertEqual(self.bot.sent[0][1], channel_module.to_html(channel_module.RESET_DONE))
        self.assertEqual(self.agent.seen, [], 'a command never reaches Claude')

    def test_status_is_sent_formatted(self):
        run(self.channel.on_status(update(OPERATOR), self.context))

        self.assertEqual(self.bot.sent, [(OPERATOR, f'<b>Up</b> for chat {OPERATOR}', 'HTML')])

    def test_an_unknown_command_names_the_real_ones(self):
        run(self.channel.on_unknown(update(OPERATOR, '/foo'), self.context))

        self.assertEqual(self.bot.sent[0][1], channel_module.UNKNOWN_COMMAND)

    def test_strangers_get_no_commands_either(self):
        with self.assertLogs(channel_module.log, level='WARNING'):
            for handler in (self.channel.on_reset, self.channel.on_status, self.channel.on_unknown):
                run(handler(update(STRANGER), self.context))

        self.assertEqual((self.agent.resets, self.bot.sent), ([], []))


class Send(unittest.TestCase):

    def test_rejected_html_falls_back_to_plain_text(self):
        bot = FakeBot(reject_html=True)

        with self.assertLogs(channel_module.log, level='WARNING'):
            run(send(bot, OPERATOR, '**hi** there'))

        self.assertEqual(bot.sent, [(OPERATOR, '**hi** there', None)])

    def test_a_long_reply_arrives_in_pieces_in_order(self):
        bot = FakeBot()
        text = '\n\n'.join(f'part {i} ' + 'x' * 1000 for i in range(8))
        run(send(bot, OPERATOR, text))

        self.assertGreater(len(bot.sent), 1)
        self.assertTrue(all(len(t) <= 4096 for _, t, _ in bot.sent))
        self.assertTrue(bot.sent[0][1].startswith('part 0'))
        self.assertIn('part 7', bot.sent[-1][1])

    def test_html_that_grows_past_the_limit_goes_plain(self):
        bot = FakeBot()
        run(send(bot, OPERATOR, '<' * 3000))  # each < becomes &lt;: 12000 characters of HTML

        self.assertEqual(bot.sent, [(OPERATOR, '<' * 3000, None)])


class Unprompted(unittest.TestCase):

    def tick(self, *items, written='October went well.'):
        sent, kept, asked = [], [], []

        async def poll(now):
            return list(items)

        async def brief(chat_id, instruction):
            asked.append(instruction)
            return written

        async def inform(chat_id, text):
            kept.append(text)

        registry = Registry()
        registry.add_poller(poll)
        agent = SimpleNamespace(registry=registry, brief=brief, inform=inform)
        run(channel_module.tick_once(self.bot, agent, {OPERATOR}))

        return [t for _, t, _ in self.bot.sent], kept, asked

    def setUp(self):
        self.bot = FakeBot()

    def test_an_ask_is_written_by_claude_then_sent_and_kept(self):
        sent, kept, asked = self.tick(Ask(OPERATOR, '(review October)'), (OPERATOR, 'Reminder'))

        self.assertEqual(asked, ['(review October)'])
        self.assertEqual(kept, ['October went well.', 'Reminder'])
        self.assertEqual(len(sent), 2)

    def test_an_ask_that_comes_to_nothing_sends_nothing(self):
        sent, kept, _ = self.tick(Ask(OPERATOR, '(review October)'), written=None)

        self.assertEqual((sent, kept), ([], []))

    def test_an_ask_for_a_stranger_is_never_written(self):
        with self.assertLogs(channel_module.log, level='WARNING'):
            _, _, asked = self.tick(Ask(STRANGER, '(review October)'))

        self.assertEqual(asked, [])


if __name__ == '__main__':
    unittest.main()


class Errors(unittest.TestCase):
    ''' a dropped polling connection is a one-line warning; anything else keeps its traceback '''

    def test_a_dropped_poll_is_a_warning(self):
        from types import SimpleNamespace
        from telegram.error import NetworkError

        with self.assertLogs('shelly.channels.telegram', level='WARNING') as logs:
            asyncio.run(channel_module.on_error(None, SimpleNamespace(error=NetworkError('httpx.ReadError: '))))

        self.assertEqual([r.levelname for r in logs.records], ['WARNING'])
        self.assertIsNone(logs.records[0].exc_info)

    def test_a_handler_failure_is_an_error(self):
        from types import SimpleNamespace

        with self.assertLogs('shelly.channels.telegram', level='WARNING') as logs:
            asyncio.run(channel_module.on_error(object(), SimpleNamespace(error=RuntimeError('boom'))))

        self.assertEqual([r.levelname for r in logs.records], ['ERROR'])
