import asyncio
import os
import time
import uuid
import certifi
import operator

from dotenv import load_dotenv
from contextlib import ExitStack
from typing import TypedDict, Annotated

from mcp_client import (
    extract_destination,
    weather_mcp_search,
    forecast_mcp_search,
)

load_dotenv()

# =========================
# SSL Configuration
# =========================

os.environ["SSL_CERT_FILE"] = certifi.where()
os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()


# =========================
# LangChain / LangGraph
# =========================

from langgraph.graph import StateGraph, START, END
from langgraph.checkpoint.mysql.pymysql import PyMySQLSaver

from langchain_core.messages import (
    AnyMessage,
    HumanMessage,
    AIMessage,
    SystemMessage,
)

from langchain_groq import ChatGroq

# =========================
# Project Tools
# =========================

from mcp_client import tavily_mcp_search, aviation_mcp_call

# =========================
# Environment Variables
# =========================

GROQ_API_KEY = os.getenv("GROQ_API_KEY")

if not GROQ_API_KEY:
    raise ValueError("GROQ_API_KEY is missing. Please add it to your .env file.")


def get_database_url():

    database_url = os.getenv("DATABASE_URL")

    if not database_url:
        raise ValueError(
            "DATABASE_URL is missing. Please add your MySQL database URL to .env"
        )

    return database_url


# =========================
# LLM Configuration
# =========================

llm = ChatGroq(
    model="openai/gpt-oss-120b",
    api_key=GROQ_API_KEY,
    temperature=0.2,
    max_tokens=2000,
    max_retries=0,
)


# =========================
# Prompt Size Control
# =========================


def limit_text(data, max_chars=1500):

    text = str(data)

    if len(text) > max_chars:
        return text[:max_chars] + "\n[Information truncated to save tokens]"

    return text


# =========================
# Groq Retry Mechanism
# =========================


def invoke_llm_with_retry(messages):

    max_attempts = 2

    for attempt in range(max_attempts):

        try:

            response = llm.invoke(messages)

            return response

        except Exception as e:

            error_message = str(e).lower()

            is_rate_limit = (
                "rate_limit_exceeded" in error_message
                or "tokens per minute" in error_message
                or "request too large" in error_message
            )

            if is_rate_limit and attempt < max_attempts - 1:

                print(
                    "Groq token limit reached. " "Waiting 65 seconds before retrying..."
                )

                time.sleep(65)

                continue

            raise


# =========================
# Travel State
# =========================


class TravelState(TypedDict):

    messages: Annotated[list[AnyMessage], operator.add]

    user_query: str

    flight_results: str

    hotel_results: str

    itinerary: str

    llm_calls: int

    weather_results: str


# =========================
# Flight Agent
# =========================

FLIGHT_AGENT_PROMPT = """
You are a travel flight expert.

User Query:
{query}

Airport Information:
{airport_data}

Airline Information:
{airline_data}

Generate:
1. Likely departure airport
2. Likely arrival airport
3. Airlines serving this route
4. Typical flight duration
5. Estimated airfare range
6. Peak season pricing warning
7. Booking advice

Return concise travel guidance.
"""


def flight_agent(state: TravelState):

    print("\nINSIDE FLIGHT AGENT\n")

    query = state["user_query"]

    try:

        airports = asyncio.run(aviation_mcp_call("list_airports"))

        airlines = asyncio.run(aviation_mcp_call("list_airlines"))

        print("\nAIRPORTS:", airports)
        print("\nAIRLINES:", airlines)

        prompt = FLIGHT_AGENT_PROMPT.format(
            query=query,
            airport_data=str(airports)[:3000],
            airline_data=str(airlines)[:3000],
        )

        response = llm.invoke(
            [
                SystemMessage(content="You are an expert travel flight planner."),
                HumanMessage(content=prompt),
            ]
        )

        flight_data = response.content

    except Exception as exc:

        flight_data = f"Flight information unavailable: {exc}"

    return {
        "flight_results": flight_data,
        "messages": [AIMessage(content="Flight recommendations generated")],
        "llm_calls": state.get("llm_calls", 0) + 1,
    }


# =========================
# Hotel Agent
# =========================


def hotel_agent(state: TravelState):

    query = f"Best hotels for {state['user_query']}"

    print("Hotel Agent: Searching hotels...")

    try:

        hotel_results = asyncio.run(tavily_mcp_search(query))

        hotel_results = limit_text(hotel_results, 1500)

    except Exception as exc:

        print(
            f"HOTEL AGENT MCP ERROR: " f"{type(exc).__name__}: {exc}",
            flush=True,
        )

        hotel_results = f"Hotel information unavailable: {exc}"

    return {
        "hotel_results": hotel_results,
        "messages": [AIMessage(content="Hotel information fetched.")],
        "llm_calls": state.get("llm_calls", 0) + 1,
    }


# =========================
# Weather Agent
# =========================


def weather_agent(state: TravelState):

    city = extract_destination(state["user_query"])

    try:

        weather_data = asyncio.run(weather_mcp_search(city))

        forecast_data = asyncio.run(forecast_mcp_search(city))

        weather_results = f"""
Current Weather:
{weather_data}

Forecast:
{forecast_data}
"""

    except Exception as exc:

        print(
            f"WEATHER AGENT MCP ERROR: " f"{type(exc).__name__}: {exc}",
            flush=True,
        )

        weather_results = (
            f"Live weather information for {city} "
            "is temporarily unavailable. Give general "
            "seasonal guidance and advise the traveler "
            "to verify the forecast before departure."
        )

    return {
        "weather_results": weather_results,
        "messages": [AIMessage(content="Weather information processed.")],
    }


# =========================
# Itinerary Agent
# =========================


def itinerary_agent(state: TravelState):

    print("Itinerary Agent: Generating itinerary...")

    prompt = f"""
Create a practical and budget-friendly travel itinerary.

User Query:
{limit_text(state['user_query'], 700)}

Flight Results:
{limit_text(state['flight_results'], 1500)}

Hotel Results:
{limit_text(state['hotel_results'], 1500)}

Weather Results:
{limit_text(state.get('weather_results', ''), 1500)}

Requirements:
1. Create a day-by-day itinerary.
2. Include important attractions.
3. Suggest practical transportation.
4. Consider the user's budget.
5. Keep the response concise and useful.

Do not invent flight or hotel details.
"""

    response = invoke_llm_with_retry(
        [
            SystemMessage(
                content=(
                    "You are an expert AI travel planner. "
                    "Generate accurate and practical itineraries."
                )
            ),
            HumanMessage(content=prompt),
        ]
    )

    return {
        "itinerary": limit_text(response.content, 2500),
        "messages": [response],
        "llm_calls": state.get("llm_calls", 0) + 1,
    }


# =========================
# Final Response Agent
# =========================


def final_agent(state: TravelState):

    print("Final Agent: Preparing final travel response...")

    final_prompt = f"""
Generate the final travel response for the user.

User Request:
{limit_text(state['user_query'], 700)}

Flights:
{limit_text(state['flight_results'], 1000)}

Hotels:
{limit_text(state['hotel_results'], 1000)}

Weather:
{limit_text(state.get('weather_results', ''), 1000)}

Itinerary:
{limit_text(state['itinerary'], 2500)}

Format the response using these sections:

1. Trip Summary
2. Flight Information
3. Hotel Suggestions
4. Weather Information
5. Day-by-Day Itinerary
6. Estimated Budget
7. Final Recommendations

Important Instructions:

- Be clear and practical.
- Keep the answer concise.
- Do not invent prices or availability.
- Mention that live flight API may not provide ticket prices
  if pricing is unavailable.
- Use the generated itinerary as the basis for the final plan.
"""

    response = invoke_llm_with_retry(
        [
            SystemMessage(
                content=(
                    "You are a professional AI travel booking assistant. "
                    "Prepare clear and useful travel plans."
                )
            ),
            HumanMessage(content=final_prompt),
        ]
    )

    return {
        "messages": [response],
        "llm_calls": state.get("llm_calls", 0) + 1,
    }


# =========================
# Build LangGraph Workflow
# =========================

graph = StateGraph(TravelState)

graph.add_node("flight_agent", flight_agent)
graph.add_node("hotel_agent", hotel_agent)
graph.add_node("weather_agent", weather_agent)
graph.add_node("itinerary_agent", itinerary_agent)
graph.add_node("final_agent", final_agent)


# =========================
# Workflow Connections
# =========================

graph.add_edge(START, "flight_agent")

graph.add_edge("flight_agent", "hotel_agent")

graph.add_edge("hotel_agent", "weather_agent")

graph.add_edge("weather_agent", "itinerary_agent")

graph.add_edge("itinerary_agent", "final_agent")

graph.add_edge("final_agent", END)


# =========================
# MySQL Checkpointer
# =========================

DATABASE_URL = get_database_url()

_stack = ExitStack()

checkpointer = _stack.enter_context(PyMySQLSaver.from_conn_string(DATABASE_URL))

checkpointer.setup()


# =========================
# Compile Travel Graph
# =========================

travel_graph = graph.compile(checkpointer=checkpointer)


# =========================
# Function for FastAPI
# =========================


def run_travel_agent(user_input: str, thread_id: str | None = None):

    if not thread_id:

        thread_id = f"user_{uuid.uuid4().hex}"

    config = {"configurable": {"thread_id": thread_id}}

    print("Journeo: Starting travel planning workflow...")

    result = travel_graph.invoke(
        {
            "messages": [HumanMessage(content=user_input)],
            "user_query": user_input,
            "flight_results": "",
            "hotel_results": "",
            "weather_results": "",
            "itinerary": "",
            "llm_calls": 0,
        },
        config=config,
    )

    final_answer = result["messages"][-1].content

    print("Journeo: Travel planning completed.")

    return {
        "thread_id": thread_id,
        "answer": final_answer,
        "flight_results": result.get("flight_results", ""),
        "hotel_results": result.get("hotel_results", ""),
        "weather_results": result.get("weather_results", ""),
        "itinerary": result.get("itinerary", ""),
        "llm_calls": result.get("llm_calls", 0),
    }
