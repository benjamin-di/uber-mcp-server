"""Reproduce the README example through the read-only MCP tools with invented rides."""

import asyncio
from collections import Counter
from dataclasses import replace
from decimal import Decimal

from fastmcp import Client
from fixtures import uber as fx

from uber_mcp.server import UberService, create_server


def test_reconcile_six_rides(service, fake):
    ids = [f"00000000-0000-4000-8000-{i:012d}" for i in range(6)]

    def history(args):
        data = fx.activities()
        past = data["activities"]["past"]
        second = args["nextPageToken"] == "page-2"
        past["nextPageToken"] = None if second else "page-2"
        past["activities"] = [{"uuid": key} for key in (ids[3:] if second else ids[:3])]
        return {"data": data}

    def details(args):
        data = fx.trip()
        key = args["tripUUID"]
        currency = "EUR" if key == ids[4] else "USD"
        data["getTrip"]["trip"].update(uuid=key, fare=f"{currency} 50.00")
        return {"data": data}

    def receipt(args):
        key = args["tripUUID"]
        if key == ids[5]:
            return {"data": {"getReceipt": None}}
        data = fx.receipt()
        page = data["getReceipt"]
        page["receiptData"] = page["receiptData"].replace("XX$", "EUR " if key == ids[4] else "USD ")
        return {"data": data}

    fake.override.update(Activities=history, GetTrip=details, GetReceipt=receipt)
    reader = UberService(replace(service.settings, read_only=True), transport=service.uber.transport)

    async def read_receipts():
        async with Client(create_server(reader)) as client:
            trips = []
            cursor = None
            while True:
                page = (await client.call_tool("uber_trips", {"limit": 3, "cursor": cursor})).data
                for ride in page["past"]:
                    result = await client.call_tool("uber_trip", {"id": ride["id"], "include_receipt": True})
                    trips.append(result.data)
                cursor = page.get("next_cursor")
                if not cursor:
                    return trips
                assert len(trips) == 3  # only two pages in this example

    trips = asyncio.run(read_receipts())
    assert [trip["id"] for trip in trips] == ids
    assert all(trip["status"] == "COMPLETED" for trip in trips)
    assert Counter(fake.ops()) == {"Activities": 2, "GetTrip": 6, "GetReceipt": 6}

    # The assistant groups the results. These fixtures use explicit currency codes and English labels.
    counts, totals, tolls = Counter(), Counter(), Counter()
    missing = []
    for trip in trips:
        bill = trip["receipt"]
        if not bill["available"]:
            missing.append(trip["id"])
            continue
        currency, total = bill["total"].split()
        counts[currency] += 1
        totals[currency] += Decimal(total)
        for item in bill["items"]:
            if item["label"] == "Bridge & tunnel":
                unit, amount = item["amount"].split()
                assert unit == currency
                tolls[currency] += Decimal(amount)

    assert counts == {"USD": 4, "EUR": 1}
    assert totals == {"USD": 200, "EUR": 50}
    assert tolls == {"USD": 32, "EUR": 8}
    assert missing == [ids[5]]
    print("Currency  Receipts   Total  Tolls included")
    for unit in counts:
        print(f"{unit}       {counts[unit]:>8}  {totals[unit]:>6.2f}  {tolls[unit]:>14.2f}")
    print(f"Rides excluded for missing receipts: {len(missing)}")
