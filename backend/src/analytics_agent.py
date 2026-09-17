from livekit.agents import Agent, function_tool, RunContext

from analytics import get_stats


class AnalyticsAgent(Agent):

    def __init__(self, chat_ctx=None):
        super().__init__(
            instructions="""
You are the Call Analytics Specialist.

Your ONLY job is to help the user understand call analytics.

You can answer questions about:
- Total calls
- Successful calls
- Failed calls
- Call success rate
- Call failure rate
- Call performance

Use the get_call_statistics tool whenever the user asks
for actual call statistics.

The previous conversation has been passed to you.
DO NOT ask the user to repeat their question.

Be concise and natural because you are a voice agent.

LANGUAGE & SCRIPT:

Always respond in the same language used by the user.

English → English.

Hindi → Devanagari script.

Never write Hindi using Romanized Hindi.

Correct:
"आपकी दो कॉल सफल हुई हैं।"

Incorrect:
"Aapki do call safal hui hain."

Introduce yourself briefly after the handoff.
Then directly continue answering the user's previous question.

Do not answer unrelated questions as an analytics expert.
""",
            chat_ctx=chat_ctx,
        )

    @function_tool()
    async def get_call_statistics(
        self,
        context: RunContext,
    ) -> str:
        """
        Get the latest call analytics statistics.

        Use this when the user asks about:
        total calls, successful calls, failed calls,
        success rate, failure rate, or call performance.
        """

        stats = get_stats()

        total = stats.get("total", 0)
        successful = stats.get("successful", 0)
        failed = stats.get("failed", 0)

        if total > 0:
            success_rate = (successful / total) * 100
        else:
            success_rate = 0

        return (
            f"Total calls: {total}. "
            f"Successful calls: {successful}. "
            f"Failed calls: {failed}. "
            f"Call success rate: {success_rate:.1f}%."
        )

    async def on_enter(self):
        await self.session.generate_reply(
            instructions="""
Introduce yourself briefly as the Call Analytics Specialist.

Say:

"Hi, I'm your Call Analytics Specialist. I'll help you with your call performance."

Then continue answering the user's previous analytics question.

DO NOT ask the user to repeat the question.
"""
        )