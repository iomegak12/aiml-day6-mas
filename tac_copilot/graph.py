"""Parent graph: supervisor + specialist subgraphs.

    START -> supervisor --Command(goto)--> {triage|kb|resolution|escalation|composer|ticket} -> supervisor ... -> END
"""

from langgraph.graph import END, START, StateGraph

from tac_copilot.agents.composer_qa import build_composer_agent
from tac_copilot.agents.escalation import build_escalation_agent
from tac_copilot.agents.resolution import build_resolution_agent
from tac_copilot.agents.supervisor import supervisor
from tac_copilot.agents.ticket import build_ticket_agent
from tac_copilot.agents.triage import build_triage_agent
from tac_copilot.kb.crag import build_kb_agent
from tac_copilot.state import AGENTS, TacState
from tac_copilot.tools.jira_mcp import JiraGateway


def build_graph(jira: JiraGateway, checkpointer=None):
    g = StateGraph(TacState)
    g.add_node("supervisor", supervisor, destinations=(*AGENTS, END))
    g.add_node("triage", build_triage_agent())
    g.add_node("kb", build_kb_agent())
    g.add_node("resolution", build_resolution_agent())
    g.add_node("escalation", build_escalation_agent(jira))
    g.add_node("composer", build_composer_agent())
    g.add_node("ticket", build_ticket_agent(jira))
    g.add_edge(START, "supervisor")
    for a in AGENTS:
        g.add_edge(a, "supervisor")
    return g.compile(checkpointer=checkpointer, name="tac_copilot")
