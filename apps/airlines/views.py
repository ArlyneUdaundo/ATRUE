import json
import logging
import os
import re
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from transactions.cart import add_booking_to_cart, create_single_booking_order
from transactions.establishment_flow import add_booking as add_establishment_booking
from accounts.roles import (
    FULL_ACCESS_TYPES,
    can_access_module,
    can_create_flight,
    can_create_establishment,
    effective_role_keys,
    owner_role_keys,
)
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Case, Count, Exists, ExpressionWrapper, F, IntegerField, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Coalesce
from django.http import HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.http import urlencode
from django.utils.text import slugify
from django.views.decorators.clickjacking import xframe_options_sameorigin

from atrue_core.decorators import manager_required, student_booking_required
from atrue_core.image_utils import (
    delete_image_record,
    validate_establishment_photos,
)
from atrue_core.location_hierarchy import country_province_keys, location_matches
from atrue_core.slugs import get_object_by_slug_or_404
from atrue_core.services import (
    bill_for_booking,
    bill_items_total,
    checkout,
    compute_airline_bill,
    confirm_booking,
    create_bill,
    decline_booking,
    log_activity,
    record_payment,
    resource_is_bookable,
)
from locations.geonames_service import search_worldwide_places

from . import passenger_details_sample as pd_sample

from .itineraries import (
    DEFAULT_BAGGAGE_RATE,
    DEFAULT_TIMEZONE_FALLBACK as DEFAULT_AIRPORT_TIMEZONE,
    MAX_ITINERARY_SEGMENTS,
    airport_timezone,
    baggage_charge_for_kg,
    combine_local,
    format_duration,
    itinerary_timing,
    layover_minutes,
    parse_clock,
    segment_duration_minutes,
)
from .fleet_data import (
    CABIN_LABELS,
    derive_markers,
    iter_seats,
    seat_map_label,
)
from .layouts import build_seat_map
from .live_flights import LiveFlightSearchError, offer_rows, search_offers
from .models import (
    Airline,
    AirlineFareRule,
    AirlineFleet,
    AirlinePhoto,
    Aircraft,
    AircraftType,
    Airport,
    Booking,
    Cabin,
    FARE_CLASS_CHOICES,
    Flight,
    FlightItinerary,
    FlightOfferSnapshot,
    ROUTE_SCOPE_CHOICES,
    Seat,
    SeatLayout,
    SeatType,
    Service,
    TripRole,
    TripSegment,
)
from .passenger_pricing import (
    age_on_date,
    category_for_age,
    category_pricing,
    fare_rules_for_legs,
    money as passenger_money,
    quote_passenger_legs,
)
from .route_scope import normalize_route_scope, route_scope_for_legs
from .sample_flights import sample_results
from .seat_catalog import (
    apply_configured_seat_row_types, apply_default_seat_types,
    ensure_seat_types,
)

logger = logging.getLogger(__name__)


def _serialize_airport(airport):
    cities = [p for p in (airport.city, airport.country) if p]
    return {
        'id': airport.pk,
        'name': airport.airport_name,
        'iata': airport.iata_code,
        'icao': airport.icao_code,
        'code': airport.code,
        'city': airport.city,
        'country': airport.country,
        'country_code': airport.country_code,
        'region': airport.region,
        'address': airport.address,
        'label': f"{airport.code} — {', '.join(cities)}",
    }


def _airport_endpoint_payload(airport):
    """Denormalised flight fields derived from the passenger's chosen airport."""
    return {
        'airport': airport,
        'name': airport.city or airport.airport_name,
        'code': airport.code,
        'country': airport.country,
        'region': airport.region,
        'address': airport.address,
        'municipality': airport.city,
    }


def airports_api(request):
    """JSON endpoint backing the worldwide airport picker.

    Search is server-side (name / IATA / ICAO / city / address / country / region) so the
    whole world list never has to be shipped to the browser.  ``?id=N`` returns a
    single airport for pre-filled form values.  ``?country=Philippines`` (or an ISO
    alpha-2 code such as ``PH``) narrows the suggestions to one country, which is how
    the Domestic / International selector steers the flight search form.
    """
    q = (request.GET.get('q') or '').strip()
    pk = (request.GET.get('id') or '').strip()
    country = (request.GET.get('country') or '').strip()
    qs = Airport.objects.filter(status=Airport.Status.ACTIVE)
    if country:
        if len(country) == 2:
            qs = qs.filter(country_code__iexact=country)
        else:
            qs = qs.filter(country__iexact=country)

    if pk:
        try:
            airport = qs.get(pk=pk)
        except (Airport.DoesNotExist, ValueError):
            return JsonResponse({'results': []})
        return JsonResponse({'results': [_serialize_airport(airport)]})

    if q:
        # A one-character prefix is too broad to be useful and can make the
        # contains lookup scan most of the worldwide airport table.
        if len(q) < 2:
            return JsonResponse({'results': []})
        code_query = q.upper()
        exact_codes = qs.filter(
            Q(iata_code=code_query) | Q(icao_code=code_query)
        ).annotate(exact=Case(
            When(iata_code=code_query, then=Value(1)),
            When(icao_code=code_query, then=Value(2)),
            default=Value(3), output_field=IntegerField(),
        )).order_by('exact', 'airport_name')[:30]
        exact_code_results = list(exact_codes)
        if exact_code_results:
            return JsonResponse({'results': [_serialize_airport(a) for a in exact_code_results]})

        prefix_matches = (
            Q(iata_code__startswith=code_query) | Q(icao_code__startswith=code_query)
            | Q(airport_name__istartswith=q) | Q(city__istartswith=q)
            | Q(country__istartswith=q)
        )
        prefix_results = list(qs.filter(prefix_matches).annotate(match_rank=Case(
            When(iata_code__startswith=code_query, then=Value(1)),
            When(icao_code__startswith=code_query, then=Value(2)),
            When(airport_name__istartswith=q, then=Value(3)),
            When(city__istartswith=q, then=Value(4)),
            default=Value(5), output_field=IntegerField(),
        )).order_by('match_rank', 'airport_name')[:30])
        if prefix_results:
            return JsonResponse({'results': [_serialize_airport(a) for a in prefix_results]})

        airport_matches = (
            Q(airport_name__icontains=q) | Q(city__icontains=q)
            | Q(address__icontains=q) | Q(country__icontains=q) | Q(region__icontains=q)
        )
        direct_results = list(qs.filter(airport_matches).order_by('airport_name')[:30])
        if direct_results:
            return JsonResponse({'results': [_serialize_airport(a) for a in direct_results]})

        # GeoNames is useful for accent and alias variants (for example,
        # "Sao Paulo" matching an airport whose city is "São Paulo"), but is
        # unnecessary for ordinary airport names, cities and IATA codes.
        for place in search_worldwide_places(q, limit=30):
            if place['level'] == 'city':
                airport_matches |= Q(
                    city__iexact=place['municipality'],
                    country_code__iexact=place['country_code'],
                )
            elif place['level'] == 'province':
                airport_matches |= Q(
                    region__iexact=place['province'],
                    country_code__iexact=place['country_code'],
                )
        qs = qs.filter(airport_matches).annotate(exact=Case(
            When(iata_code__iexact=q, then=Value(1)),
            When(icao_code__iexact=q, then=Value(2)),
            default=Value(3), output_field=IntegerField(),
        )).order_by('exact', 'airport_name')[:30]
    else:
        qs = qs.order_by('city', 'airport_name')[:10]

    return JsonResponse({'results': [_serialize_airport(a) for a in qs]})


def _parse_dt(value):
    if not value:
        return None
    value = value.replace('T', ' ')
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _parse_date(value):
    """Parse an ISO date string ("YYYY-MM-DD") or return None."""
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip())
    except (TypeError, ValueError):
        return None


def _cutoff_statuses():
    return (Booking.Status.CANCELLED, Booking.Status.DECLINED,
            Booking.Status.COMPLETED, Booking.Status.CHECKED_OUT)


def _booked_seats(flight, segment=TripSegment.DEPARTURE):
    """How many seats are already sold on one leg of a journey."""
    if segment == TripSegment.RETURN:
        qs = Booking.objects.filter(return_flight=flight)
    else:
        qs = Booking.objects.filter(flight=flight)
    return qs.exclude(status__in=_cutoff_statuses()).aggregate(
        total=Count('seat_entries', filter=Q(seat_entries__segment=segment))
    )['total'] or 0


def _booked_seat_numbers(flight, segment=TripSegment.DEPARTURE):
    """All seat numbers currently assigned on one leg (taken seats, BR-043).

    Scoped by segment because a round-trip passenger holds a seat on each leg,
    and 12A outbound is still free to be taken inbound.
    """
    if segment == TripSegment.RETURN:
        qs = Booking.BookingSeat.objects.filter(
            booking__return_flight=flight, segment=TripSegment.RETURN)
    else:
        qs = Booking.BookingSeat.objects.filter(
            booking__flight=flight, segment=TripSegment.DEPARTURE)
    return set(qs.exclude(booking__status__in=_cutoff_statuses())
               .values_list('seat_number', flat=True))


def _seat_map(flight, segment=TripSegment.DEPARTURE):
    """The flight's real cabin layout, built from its airline's aircraft.

    Each cabin carries the fare that flight sells it at, so the booking page can
    price a cabin without knowing which field the fare lives in.
    """
    seat_map = build_seat_map(flight, _booked_seat_numbers(flight, segment))
    flight_prices = getattr(flight, 'seat_type_prices', {}) or {}
    for cabin in seat_map['cabins']:
        cabin['fare'] = flight.fare_for(cabin['key'])
        for row in cabin.get('rows', []):
            for block in row.get('blocks', []):
                for seat in block.get('cols', []):
                    code = seat.get('seat_type')
                    if (seat.get('seat') and seat.get('price_override') is None
                            and code in flight_prices):
                        seat['price'] = Decimal(str(flight_prices[code]))
    return seat_map


def _position_label(position):
    return {'window': 'Window', 'middle': 'Middle', 'aisle': 'Aisle'}.get(
        position, 'Seat')


def _customer_seat_map(real_map, cabin, aircraft, currency_prefix):
    """Flatten one cabin into the row/seat shape the passenger picker reads."""
    rows = []
    letters = []
    for row_index, row in enumerate(cabin.get('rows', [])):
        seats = []
        for block_index, block in enumerate(row.get('blocks', [])):
            first_in_block = True
            for col in block.get('cols', []):
                if col.get('seat'):
                    if row_index == 0:
                        letters.append(col.get('label', ''))
                    price = col.get('price') or 0
                    seats.append({
                        'number': col['seat'],
                        'letter': col.get('label', ''),
                        'taken': col.get('taken', False),
                        'price': float(price),
                        'price_text': f'{currency_prefix}{Decimal(price):,.2f}',
                        'category': col.get('seat_type') or 'standard',
                        'category_label': col.get('seat_type_label') or 'Standard seat',
                        'color': col.get('color') or '',
                        'position': col.get('position', 'middle'),
                        'position_label': _position_label(col.get('position')),
                        'aisle_before': block_index > 0 and first_in_block,
                    })
                    first_in_block = False
        rows.append({'row': row.get('row'), 'seats': seats,
                     'is_exit': row.get('is_exit', False)})
    return {
        'aircraft': aircraft,
        'layout': real_map.get('seat_map', ''),
        'cabin': cabin.get('label', 'Economy'),
        'cabin_pitch': '',
        'blocks': [], 'letters': letters, 'aisle_starts': [],
        'rows': rows, 'exit_rows': [], 'front_rows': [],
    }


def _customer_seat_types(real_map, currency_prefix):
    """Every seat type in use on the aircraft, priced for the legend."""
    types = {}
    for cabin in real_map.get('cabins', []):
        for row in cabin.get('rows', []):
            for block in row.get('blocks', []):
                for col in block.get('cols', []):
                    if not col.get('seat'):
                        continue
                    code = col.get('seat_type') or 'standard'
                    price = col.get('price') or 0
                    types.setdefault(code, {
                        'key': code,
                        'label': col.get('seat_type_label') or 'Standard seat',
                        'price': float(price),
                        'price_text': f'{currency_prefix}{Decimal(price):,.2f}',
                        'color': col.get('color') or '',
                    })
    return sorted(types.values(), key=lambda item: item['label'])


def _flight_seat_type_prices(flight, real_map, currency_prefix):
    """Show all configured seat type prices, including types not on this layout."""
    prices = {
        item['key']: item
        for item in _customer_seat_types(real_map, currency_prefix)
    }
    flight_prices = getattr(flight, 'seat_type_prices', {}) or {}
    for seat_type in SeatType.objects.all().order_by('name'):
        if seat_type.code in flight_prices:
            amount = Decimal(str(flight_prices[seat_type.code]))
        elif seat_type.code in prices:
            continue
        else:
            amount = Decimal(str(seat_type.default_price or 0))
        prices[seat_type.code] = {
            'key': seat_type.code,
            'label': seat_type.name,
            'price': float(amount),
            'price_text': f'{currency_prefix}{amount:,.2f}',
            'color': seat_type.color or '',
        }
    return sorted(prices.values(), key=lambda item: item['label'])


def _seat_types_note(seat_types):
    if any(item['price'] for item in seat_types):
        return ('Seat prices are per seat, per traveller, and are added to the '
                'booking total. The price shown on each seat is the price charged.')
    return ('No paid seat price is configured for this flight. Seat selection '
            'has no additional charge.')


def _seats_exist(flight, seat_numbers):
    """Whether every seat number is one the flight's own layout actually has."""
    if not seat_numbers:
        return True
    layout = flight.seat_layout_record
    if layout is None:
        return False
    real = set(Seat.objects.filter(seat_layout=layout, seat_number__in=seat_numbers)
               .values_list('seat_number', flat=True))
    return real == set(seat_numbers)


def _seat_selection(flight, seat_numbers, fare_class):
    """Resolve chosen seats to their cabin, type and price for one leg.

    The database, not the posted form, decides whether a seat exists, belongs to
    the cabin being sold, and is still available.  Returning a message alongside
    the lookup lets every caller reject a stale or forged selection the same way.
    """
    from airlines.seat_catalog import seat_quote

    numbers = [str(number or '').strip().upper() for number in seat_numbers
               if str(number or '').strip()]
    if not numbers:
        return {}, ''
    layout = flight.seat_layout_record
    if layout is None:
        return {}, 'This aircraft has no seat layout configured.'
    seats = (Seat.objects.filter(seat_layout=layout, seat_number__in=numbers)
             .select_related('cabin', 'seat_type'))
    found = {seat.seat_number: seat for seat in seats}
    missing = [number for number in numbers if number not in found]
    if missing:
        return {}, f"Seat {missing[0]} is not on this aircraft."
    resolved = {}
    for number in numbers:
        seat = found[number]
        if fare_class and seat.cabin.fare_class != fare_class:
            label = seat.cabin.label
            return {}, (f"Seat {number} is in {label}; this booking is for "
                        f"{dict(FARE_CLASS_CHOICES).get(fare_class, fare_class)}.")
        if not seat.is_available:
            return {}, f"Seat {number} is no longer available. Please choose another seat."
        quote = seat_quote(seat)
        flight_prices = getattr(flight, 'seat_type_prices', {}) or {}
        if seat.price_override is None and quote['code'] in flight_prices:
            quote['price'] = Decimal(str(flight_prices[quote['code']]))
        resolved[number] = {'seat': seat, **quote}
    return resolved, ''


def _posted_seat_list(request, index):
    """The seats posted for one leg of a connecting journey, in passenger order.

    The itinerary booking form names its seat fields per leg
    (``seg_0_seat_numbers``, ``seg_1_seat_numbers``, ...) so two legs of the same
    journey can never submit into one field.  Each field carries that leg's
    *whole* seat list for the party, pipe separated, because that list is also
    what fixes the number of passengers: one entry per traveller, on every leg.
    A form that sent only the lead seat falls back to ``seg_<index>_primary_seat``.
    """
    seats = []
    for value in request.POST.getlist(f'seg_{index}_seat_numbers'):
        seats.extend(part for part in
                     (p.strip().upper() for p in str(value).split('|'))
                     if part)
    if not seats:
        primary = (request.POST.get(f'seg_{index}_primary_seat') or '').strip().upper()
        if primary:
            seats = [primary]
    return seats


def _aircraft_conflict(aircraft, departure, arrival, exclude_id=None):
    """An ASSIGNED aircraft must never fly (or be maintained) twice at once (BR-041)."""
    qs = Flight.objects.filter(aircraft=aircraft).exclude(
        status__in=[Flight.Status.CANCELLED, Flight.Status.COMPLETED]
    )
    if exclude_id:
        qs = qs.exclude(pk=exclude_id)
    if departure and arrival:
        qs = qs.filter(departure_time__lt=arrival, arrival_time__gt=departure)
    return qs.exists()


def _itinerary_search(request, dep=None, multi_legs=None):
    """Search connecting itineraries, each as one result.

    An itinerary matches on its *ends*: a MNL to DXB search must offer the
    MNL-SIN-DXB journey even though no leg flies MNL-DXB directly.

    The origin conditions and the destination conditions are applied in separate
    ``.filter()`` calls on purpose.  Django opens one join per ``filter()`` on a
    multi-valued relation, and collapsing them into a single call would force
    every condition onto the *same* leg row - demanding a leg that is both
    segment 1 and the last segment, which no journey with a stop can satisfy.  Two
    joins are safe here because ``legs`` is this itinerary's own reverse
    relation, so both ends are still drawn from one journey.
    """
    last_order = Flight.objects.filter(
        itinerary=OuterRef('pk')).order_by('-segment_order').values(
        'segment_order')[:1]

    if multi_legs:
        # A multi-city search is bookable only when the stored itinerary has
        # the same airport sequence and travel dates as the submitted segments.
        # Never fill gaps with unrelated single-flight or sample rows.
        itineraries = list(FlightItinerary.objects.filter(
            status__in=(FlightItinerary.Status.SCHEDULED,
                        FlightItinerary.Status.DELAYED)
        ).select_related('airline').prefetch_related(
            'legs__origin_airport', 'legs__destination_airport'))
        expected = []
        for leg in multi_legs:
            origin_id = int(leg['origin']) if str(leg.get('origin', '')).isdigit() else None
            destination_id = int(leg['destination']) if str(leg.get('destination', '')).isdigit() else None
            expected.append((origin_id, destination_id, _parse_date(leg.get('date'))))
        now = timezone.now()
        return [itinerary for itinerary in itineraries
                if len(itinerary.ordered_legs) == len(expected)
                and all(flight.departure_time >= now
                        for flight in itinerary.ordered_legs)
                and all(
                    flight.origin_airport_id == origin_id
                    and flight.destination_airport_id == destination_id
                    and _local(flight.departure_time).date() == leg_date
                    for flight, (origin_id, destination_id, leg_date)
                    in zip(itinerary.ordered_legs, expected)
                )]

    origin = (request.GET.get('origin', '') or '').strip()
    destination = (request.GET.get('destination', '') or '').strip()
    origin_airport = (request.GET.get('origin_airport') or '').strip()
    destination_airport = (request.GET.get('destination_airport') or '').strip()

    if not origin and not destination and not origin_airport and not destination_airport and not dep:
        # No criteria at all: the browse page shows nothing rather than every
        # itinerary in the database, matching how the direct list behaves.
        return []

    itineraries = FlightItinerary.objects.filter(
        status__in=(FlightItinerary.Status.SCHEDULED,
                     FlightItinerary.Status.DELAYED)
    ).prefetch_related('legs__origin_airport', 'legs__destination_airport')

    # The journey's first leg decides where the passenger leaves from.
    if origin_airport.isdigit():
        itineraries = itineraries.filter(legs__segment_order=1,
                                         legs__origin_airport_id=int(origin_airport))
    elif origin:
        itineraries = itineraries.filter(legs__segment_order=1,
                                         legs__origin__icontains=origin)
    # ...and its last leg decides where they end up.
    if destination_airport.isdigit():
        itineraries = itineraries.filter(legs__segment_order=last_order,
                                         legs__destination_airport_id=int(destination_airport))
    elif destination:
        itineraries = itineraries.filter(legs__segment_order=last_order,
                                         legs__destination__icontains=destination)
    if dep:
        itineraries = itineraries.filter(legs__segment_order=1,
                                         legs__departure_time__date__gte=dep)
    itineraries = itineraries.distinct()

    # Structured location filters reuse the same helper as the direct list, so
    # a country/province/municipality picker means the same thing for both.
    origin_country = (request.GET.get('origin_country') or '').strip()
    origin_province = (request.GET.get('origin_province') or '').strip()
    origin_municipality = (request.GET.get('origin_municipality') or '').strip()
    destination_country = (request.GET.get('destination_country') or '').strip()
    destination_province = (request.GET.get('destination_province') or '').strip()
    destination_municipality = (request.GET.get('destination_municipality') or '').strip()

    results = list(itineraries.select_related('airline'))
    if origin_country or origin_province or origin_municipality:
        origin_keys = country_province_keys(origin_country) if origin_country else None
        results = [it for it in results if it.first_leg and location_matches(
            {'province': [it.first_leg.origin_province or ''],
             'municipality': [it.first_leg.origin_municipality or ''],
             'barangay': [], 'loc_text': ''},
            origin_province, origin_municipality, '',
            country=origin_country, country_provinces=origin_keys)]
    if destination_country or destination_province or destination_municipality:
        destination_keys = (country_province_keys(destination_country)
                            if destination_country else None)
        results = [it for it in results if it.last_leg and location_matches(
            {'province': [it.last_leg.destination_province or ''],
             'municipality': [it.last_leg.destination_municipality or ''],
             'barangay': [], 'loc_text': ''},
            destination_province, destination_municipality, '',
            country=destination_country, country_provinces=destination_keys)]
    now = timezone.now()
    return [itinerary for itinerary in results
            if all(leg.departure_time >= now for leg in itinerary.ordered_legs)]


def _itinerary_result_rows(itineraries):
    """Turn itineraries into search-card rows, pricing seats in one query.

    ``remaining`` is the seats left on the *tightest* leg, not the sum: one
    passenger needs one seat on every leg, so the smallest cabin is what caps
    the party.
    """
    rows = []
    all_legs = []
    for itinerary in itineraries:
        legs = itinerary.ordered_legs
        itinerary._card_legs = legs
        all_legs.extend(legs)
    booked = {}
    if all_legs:
        for flight_id, total in Booking.BookingSeat.objects.filter(
            flight__in=all_legs).exclude(
            booking__status__in=_cutoff_statuses()
        ).values_list('flight').annotate(total=Count('id')):
            booked[flight_id] = total
    for itinerary in itineraries:
        legs = itinerary._card_legs
        remaining = None
        for leg in legs:
            leg_remaining = max(0, leg.capacity - booked.get(leg.pk, 0))
            remaining = (leg_remaining if remaining is None
                         else min(remaining, leg_remaining))
        rows.append({
            'itinerary': itinerary,
            'legs': legs,
            'timing': itinerary.timing,
            'remaining': remaining if remaining is not None else 0,
        })
    return rows


def _flight_search_band(value):
    hour = _local(value).hour if value else 0
    if hour < 6:
        return 'early'
    if hour < 12:
        return 'morning'
    if hour < 18:
        return 'afternoon'
    return 'evening'


def _flight_search_stops(stops):
    if not stops:
        return 'nonstop'
    return '1' if stops == 1 else '2+'


def _flight_search_duration_bucket(minutes):
    if not minutes:
        return 'unknown'
    if minutes < 60:
        return 'lt1'
    if minutes < 180:
        return '1-3'
    if minutes < 360:
        return '3-6'
    return '6+'


def _flight_filter_groups(flights, itinerary_rows):
    """Build visible filter options and counts only from returned inventory."""
    groups = {'stops': {}, 'airline': {}, 'band': {}, 'duration': {}}

    def add(stops, airline_id, airline_name, band, duration):
        groups['stops'][stops] = groups['stops'].get(stops, 0) + 1
        groups['airline'][str(airline_id)] = (airline_name, groups['airline'].get(str(airline_id), (airline_name, 0))[1] + 1)
        groups['band'][band] = groups['band'].get(band, 0) + 1
        groups['duration'][duration] = groups['duration'].get(duration, 0) + 1

    for flight in flights:
        minutes = flight.segment_duration_minutes or 0
        if not minutes and flight.departure_time and flight.arrival_time:
            minutes = max(0, int((flight.arrival_time - flight.departure_time).total_seconds() // 60))
        flight.search_stops = 'nonstop'
        flight.search_band = _flight_search_band(flight.departure_time)
        flight.search_duration_minutes = minutes
        flight.search_duration_label = (
            format_duration(minutes) if minutes else 'Duration unavailable')
        flight.search_duration_bucket = _flight_search_duration_bucket(minutes)
        add(flight.search_stops, flight.airline_id, flight.airline.name,
            flight.search_band, flight.search_duration_bucket)
    for row in itinerary_rows:
        itinerary = row['itinerary']
        minutes = itinerary.total_duration_minutes or 0
        row['stops_bucket'] = _flight_search_stops(itinerary.stops)
        row['band'] = _flight_search_band(itinerary.departure_time)
        row['duration_bucket'] = _flight_search_duration_bucket(minutes)
        row['departure_timestamp'] = int(_local(itinerary.departure_time).timestamp()) if itinerary.departure_time else 0
        add(row['stops_bucket'], itinerary.airline_id, itinerary.airline.name,
            row['band'], row['duration_bucket'])

    labels = {
        'stops': [('nonstop', 'Non-stop'), ('1', '1 Stop'), ('2+', '2+ Stops')],
        'band': [('early', 'Early Morning', '12am–6am'),
                 ('morning', 'Morning', '6am–12pm'),
                 ('afternoon', 'Afternoon', '12pm–6pm'),
                 ('evening', 'Evening', '6pm–12am')],
        'duration': [('lt1', 'Under 1 hour'), ('1-3', '1–3 hours'),
                     ('3-6', '3–6 hours'), ('6+', '6+ hours'),
                     ('unknown', 'Duration unavailable')],
    }
    result = []
    for key, title in (('stops', 'Stops'), ('airline', 'Airlines'),
                       ('band', 'Departure Time'), ('duration', 'Duration')):
        items = []
        if key == 'airline':
            items = [{'value': value, 'label': entry[0], 'hint': '', 'count': entry[1]}
                     for value, entry in sorted(groups[key].items(), key=lambda item: item[1][0].lower())]
        else:
            for entry in labels[key]:
                value, label = entry[0], entry[1]
                hint = entry[2] if len(entry) > 2 else ''
                if groups[key].get(value):
                    items.append({'value': value, 'label': label,
                                  'hint': hint, 'count': groups[key][value]})
        if items:
            result.append({'key': key, 'title': title, 'items': items,
                           'select_all': key == 'airline'})
    return result


def _search_price_range(flights, itinerary_rows):
    fares = [Decimal(str(getattr(flight, 'search_fare', flight.economy_fare) or 0))
             for flight in flights]
    fares.extend(Decimal(str(row.get('search_fare', row['itinerary'].economy_fare) or 0))
                 for row in itinerary_rows)
    if not fares:
        return {'min': 0, 'max': 1000}
    floor_price = int(min(fares) // 500) * 500
    ceiling_price = int((max(fares) + 499) // 500) * 500
    if ceiling_price <= floor_price:
        ceiling_price = floor_price + 500
    return {'min': max(0, floor_price), 'max': ceiling_price}


def _result_badges(flights, itinerary_rows):
    """Mark the cheapest and the best results in one search, across both shapes.

    A direct flight and a connecting journey are sold on the same page, so the
    two lists are compared together: the badges have to mean "cheapest of what
    this search actually returned", not "cheapest of whichever kind this is".

    "Cheapest" is the lowest per-passenger price. "Best" is the shortest
    door-to-door time and, within that same duration, the cheapest — so it never
    lands on a slow flight just because that one is short-priced. Both badges
    only go to a result that is still bookable; ties go to the first row.
    """
    entries = []
    for flight in flights:
        entries.append({
            'obj': flight,
            'price': Decimal(getattr(flight, 'search_fare', flight.economy_fare)),
            'minutes': flight.segment_duration_minutes or 0,
            'bookable': (flight.remaining_seats or 0) > 0,
        })
    for row in itinerary_rows:
        itinerary = row['itinerary']
        entries.append({
            'obj': itinerary,
            'price': Decimal(row.get('search_fare', itinerary.economy_fare)),
            'minutes': itinerary.total_duration_minutes or 0,
            'bookable': itinerary.is_bookable() and row['remaining'] > 0,
        })

    # Keyed by primary key, not by object identity: the template looks a card up
    # with ``f.id`` while the test holds its own instance of the same row.
    flags = {entry['obj'].pk: set() for entry in entries}
    if not entries:
        return flags
    bookable = [e for e in entries if e['bookable']] or entries

    flags[min(bookable, key=lambda e: e['price'])['obj'].pk].add('cheapest')
    # ``minutes`` is a duration, so the quickest result is the *smallest* one.
    quickest = min(e['minutes'] for e in bookable)
    same_time = [e for e in bookable if e['minutes'] == quickest]
    flags[min(same_time, key=lambda e: e['price'])['obj'].pk].add('best')
    return flags


def _result_logos(flights, itinerary_rows):
    """Primary logo per airline, fetched once for the whole page.

    Each result only needs its airline's logo, but the cards are rendered from a
    list, so the lookup happens once here instead of once per card.
    """
    airline_ids = {f.airline_id for f in flights if f.airline_id}
    airline_ids.update(row['itinerary'].airline_id for row in itinerary_rows)
    logos = {}
    if airline_ids:
        photos = (AirlinePhoto.objects
                  .filter(airline_id__in=airline_ids)
                  .filter(Q(is_primary=True) | Q(is_locked_logo=True))
                  .order_by('airline_id', '-is_primary', 'id'))
        for photo in photos:
            logos.setdefault(photo.airline_id, photo)
    return logos


def _local(value):
    """A datetime in the platform zone, which is what a page prints.

    Stored times are aware UTC; the result row and the modal have to show the
    same local clock, so both read through here rather than formatting the raw
    value and hoping the caller remembered.
    """
    return timezone.localtime(value) if timezone.is_aware(value) else value


def long_date(value):
    """``Tuesday, 3 November 2026``, with no leading zero on the day.

    Assembled by hand rather than with ``%-d``, which is a glibc extension and
    raises a ValueError on Windows.
    """
    if not value:
        return ''
    value = _local(value)
    return f"{value.strftime('%A, %B')} {value.day}, {value.year}"


@xframe_options_sameorigin
def flight_list(request):
    booked_sub = Booking.objects.filter(flight=OuterRef('pk')).exclude(
        status__in=_cutoff_statuses()
    ).values('flight').annotate(total=Count('seat_entries')).values('total')

    flights = Flight.objects.select_related(
        'airline', 'aircraft', 'origin_airport', 'destination_airport',
        'paired_flight', 'paired_flight__origin_airport',
        'paired_flight__destination_airport',
    ).prefetch_related('airline__photos').filter(
        status__in=[Flight.Status.SCHEDULED, Flight.Status.DELAYED],
        # A leg that belongs to a connecting journey is not offered on its own:
        # the journey is the thing a passenger buys, so the leg would otherwise
        # appear twice — once alone and once inside the itinerary.
        itinerary__isnull=True,
    ).annotate(remaining_seats=ExpressionWrapper(
        F('total_capacity') - Coalesce(
            Subquery(booked_sub, output_field=IntegerField()), 0),
        output_field=IntegerField(),
    ))

    origin = (request.GET.get('origin', '') or '').strip()
    destination = (request.GET.get('destination', '') or '').strip()
    origin_airport = (request.GET.get('origin_airport') or '').strip()
    destination_airport = (request.GET.get('destination_airport') or '').strip()
    requested_flight_type = (request.GET.get('flight_type') or '').strip().upper()
    flight_type = (
        requested_flight_type
        if requested_flight_type in ('DOMESTIC', 'INTERNATIONAL')
        else ''
    )

    # The public search only offers departures that have not already passed,
    # including when a user opens the browse page without submitting a search.
    flights = flights.filter(departure_time__gte=timezone.now())
    origin_country = (request.GET.get('origin_country') or '').strip()
    origin_province = (request.GET.get('origin_province') or '').strip()
    origin_municipality = (request.GET.get('origin_municipality') or '').strip()
    destination_country = (request.GET.get('destination_country') or '').strip()
    destination_province = (request.GET.get('destination_province') or '').strip()
    destination_municipality = (request.GET.get('destination_municipality') or '').strip()
    trip_type = (request.GET.get('trip_type')
                 or Booking.TripType.ONE_WAY).strip().upper()
    trip_type = {
        'ONEWAY': Booking.TripType.ONE_WAY,
        'ROUND': Booking.TripType.ROUND_TRIP,
        'MULTICITY': 'MULTI_CITY',
    }.get(trip_type, trip_type)
    departure_date = request.GET.get('departure_date', '')
    return_date = request.GET.get('return_date', '')
    search_submitted = request.GET.get('search_submit') == '1'
    search_errors = []
    multicity_requested = trip_type == 'MULTI_CITY'
    if trip_type not in (
        Booking.TripType.ONE_WAY, Booking.TripType.ROUND_TRIP, 'MULTI_CITY'
    ):
        trip_type = Booking.TripType.ONE_WAY
        if search_submitted:
            search_errors.append('Choose One-way, Round-trip or Multi-city.')
    dep = _parse_date(departure_date)
    ret = _parse_date(return_date)

    # Multi-city legs arrive as parallel query lists. They are read here so the
    # server can validate each segment independently of the browser.
    multi_legs = []
    if multicity_requested and search_submitted:
        raw_origins = request.GET.getlist('leg_origin_airport')
        raw_destinations = request.GET.getlist('leg_destination_airport')
        raw_dates = request.GET.getlist('leg_departure_date')
        leg_count = max(len(raw_origins), len(raw_destinations), len(raw_dates))
        for index in range(leg_count):
            multi_legs.append({
                'index': index + 1,
                'origin': (raw_origins[index] if index < len(raw_origins) else '').strip(),
                'destination': (raw_destinations[index] if index < len(raw_destinations) else '').strip(),
                'date': (raw_dates[index] if index < len(raw_dates) else '').strip(),
            })

    def _require_active_airport(raw):
        """An active Airport for a form value, else None."""
        if not raw.isdigit():
            return None
        return Airport.objects.filter(
            pk=raw, status=Airport.Status.ACTIVE).first()

    def _flight_type_for(origin_record, destination_record):
        """'DOMESTIC', 'INTERNATIONAL' or '' when the pair cannot be judged."""
        if not origin_record or not destination_record:
            return ''
        if origin_record.pk == destination_record.pk:
            return ''
        if origin_record.country and destination_record.country:
            same = (origin_record.country_code and destination_record.country_code
                    and origin_record.country_code.upper() == destination_record.country_code.upper())
            if same:
                return 'DOMESTIC'
            if (origin_record.country_code and destination_record.country_code):
                return 'INTERNATIONAL'
            return ('DOMESTIC'
                    if origin_record.country.strip().lower()
                    == destination_record.country.strip().lower()
                    else 'INTERNATIONAL')
        return ''

    def _check_flight_type(origin_record, destination_record, label=''):
        """Append a message when the pair contradicts the chosen flight type."""
        actual = _flight_type_for(origin_record, destination_record)
        if not actual or not flight_type:
            return
        if actual != flight_type:
            subject = f'{label.capitalize()} is' if label else 'The selected route is'
            search_errors.append(
                f"{subject} {actual.title().lower()}, which does not match the "
                f"{flight_type.title().lower()} flight type. "
                f"Choose {'International' if actual == 'INTERNATIONAL' else 'Domestic'} "
                f"or pick different airports.")

    if search_submitted:
        if multicity_requested:
            if len(multi_legs) < 2:
                search_errors.append('A multi-city trip needs at least two flight segments.')
            for leg in multi_legs:
                origin_record = _require_active_airport(leg['origin'])
                destination_record = _require_active_airport(leg['destination'])
                if origin_record is None:
                    search_errors.append(
                        f'Select a valid flying-from airport for segment {leg["index"]}.')
                if destination_record is None:
                    search_errors.append(
                        f'Select a valid flying-to airport for segment {leg["index"]}.')
                if (origin_record and destination_record
                        and origin_record.pk == destination_record.pk):
                    search_errors.append(
                        f'Segment {leg["index"]} must fly to a different airport.')
                leg_date = _parse_date(leg['date'])
                if leg_date is None:
                    search_errors.append(
                        f'Select a valid departure date for segment {leg["index"]}.')
                elif leg_date < timezone.localdate():
                    search_errors.append(
                        f'Segment {leg["index"]} departure date cannot be in the past.')
                if origin_record and destination_record:
                    _check_flight_type(origin_record, destination_record,
                                       f'segment {leg["index"]}')
            if multi_legs:
                first_date = _parse_date(multi_legs[0]['date'])
                last_date = _parse_date(multi_legs[-1]['date'])
                if first_date and last_date:
                    dep = first_date
                    ret = last_date
                    departure_date = multi_legs[0]['date']
                    return_date = multi_legs[-1]['date']
        else:
            # Both endpoints are required for a flight search.  The browser
            # validates this too, but the server must not trust that client.
            destination_record = _require_active_airport(destination_airport)
            origin_record = _require_active_airport(origin_airport) if origin_airport else None
            if origin_record is None:
                search_errors.append('Select a valid flying-from airport.')
            if destination_record is None:
                search_errors.append('Select a valid flying-to airport.')
            if origin_airport:
                if origin_record and destination_record and origin_record.pk == destination_record.pk:
                    search_errors.append(
                        'Flying-from and flying-to airports must be different.')
            if origin_record and destination_record:
                _check_flight_type(origin_record, destination_record)
            if not departure_date or dep is None:
                search_errors.append('Select a valid departure date.')
            elif dep < timezone.localdate():
                search_errors.append('Departure date cannot be in the past.')
            if trip_type == Booking.TripType.ROUND_TRIP:
                if not return_date or ret is None:
                    search_errors.append('Select a valid return date.')
                elif dep and ret < dep:
                    search_errors.append(
                        'Return date cannot be earlier than departure.')
                elif ret < timezone.localdate():
                    search_errors.append('Return date cannot be in the past.')
    requested_fare_class = (request.GET.get('fare_class') or '').strip()
    fare_class = (
        requested_fare_class
        if requested_fare_class in dict(FARE_CLASS_CHOICES)
        else ''
    )
    if search_submitted and requested_fare_class and not fare_class:
        search_errors.append('Choose a valid fare class.')
    try:
        raw_passengers = request.GET.get('passengers') or '1'
        passengers = int(raw_passengers)
    except (TypeError, ValueError):
        passengers = 1
    if not 1 <= passengers <= 9:
        if search_submitted:
            search_errors.append('Passenger count must be between 1 and 9.')
        passengers = 1
    filter_party_size = bool(request.GET.get('passengers'))
    if origin:
        flights = flights.filter(origin__icontains=origin)
    if destination:
        flights = flights.filter(destination__icontains=destination)
    if origin_airport.isdigit():
        flights = flights.filter(origin_airport_id=origin_airport)
    if destination_airport.isdigit():
        flights = flights.filter(destination_airport_id=destination_airport)
    if dep:
        if search_submitted:
            flights = flights.filter(departure_time__date=dep)
        else:
            flights = flights.filter(departure_time__date__gte=dep)
    if search_submitted and multicity_requested:
        # Multi-city bookings are represented by a stored itinerary, never by
        # unrelated single-flight rows that happen to share the first date.
        flights = []
    if search_submitted and not search_errors:
        flights = flights.filter(trip_role=TripRole.OUTBOUND)
        if trip_type == Booking.TripType.ONE_WAY:
            flights = flights.filter(trip_type=Booking.TripType.ONE_WAY)
        elif trip_type == Booking.TripType.ROUND_TRIP:
            flights = flights.filter(
                trip_type=Booking.TripType.ROUND_TRIP,
                paired_flight__status__in=(
                    Flight.Status.SCHEDULED,
                    Flight.Status.DELAYED,
                ),
                paired_flight__isnull=False,
                paired_flight__departure_time__date=ret,
            )
            if origin_airport.isdigit() and destination_airport.isdigit():
                flights = flights.filter(
                    paired_flight__origin_airport_id=destination_airport,
                    paired_flight__destination_airport_id=origin_airport,
                )
            return_booked = Booking.objects.filter(
                flight_id=OuterRef('paired_flight_id')
            ).exclude(
                status__in=_cutoff_statuses()
            ).values('flight').annotate(
                total=Count('seat_entries')
            ).values('total')
            flights = flights.annotate(
                return_remaining_seats=ExpressionWrapper(
                    F('paired_flight__total_capacity') - Coalesce(
                        Subquery(return_booked, output_field=IntegerField()), 0
                    ),
                    output_field=IntegerField(),
                )
            )

    # Structured location filters (from the ATUE location picker). A country-only
    # selection is matched through the country's provinces; municipality/province
    # are matched on the flight's own structured fields.
    if origin_country or origin_province or origin_municipality:
        origin_keys = country_province_keys(origin_country) if origin_country else None
        flights = [f for f in flights if location_matches(
            {'province': [f.origin_province or ''], 'municipality': [f.origin_municipality or ''],
             'barangay': [], 'loc_text': ''},
            origin_province, origin_municipality, '',
            country=origin_country, country_provinces=origin_keys)]
    if destination_country or destination_province or destination_municipality:
        destination_keys = country_province_keys(destination_country) if destination_country else None
        flights = [f for f in flights if location_matches(
            {'province': [f.destination_province or ''], 'municipality': [f.destination_municipality or ''],
             'barangay': [], 'loc_text': ''},
            destination_province, destination_municipality, '',
            country=destination_country, country_provinces=destination_keys)]

    if search_errors:
        flights = []
    # Multi-city results are stored itineraries whose segment sequence and
    # dates match the validated search legs; no unrelated flight is substituted.
    flights = list(flights)
    itinerary_search_rows = []
    if not search_errors and not (
        search_submitted and trip_type == Booking.TripType.ROUND_TRIP
    ):
        itinerary_search_rows = _itinerary_search(
            request, dep, multi_legs if search_submitted and multicity_requested else None)
    itinerary_rows = _itinerary_result_rows(itinerary_search_rows)
    if fare_class:
        flights = [
            flight for flight in flights
            if fare_class in flight.cabin_classes
            and (
                not search_submitted
                or trip_type != Booking.TripType.ROUND_TRIP
                or fare_class in flight.return_flight.cabin_classes
            )
        ]
        itinerary_rows = [
            row for row in itinerary_rows
            if all(fare_class in leg.cabin_classes for leg in row['legs'])
        ]
    if filter_party_size:
        flights = [
            flight for flight in flights
            if flight.remaining_seats >= passengers
            and (
                not search_submitted
                or trip_type != Booking.TripType.ROUND_TRIP
                or flight.return_remaining_seats >= passengers
            )
        ]
        itinerary_rows = [
            row for row in itinerary_rows
            if row['remaining'] >= passengers
        ]
    return_rows = []
    seen_return_ids = set()
    for flight in flights:
        flight.outbound_search_fare = (
            flight.fare_for(fare_class) if fare_class else flight.economy_fare
        )
        flight.search_fare = flight.outbound_search_fare
        if search_submitted and trip_type == Booking.TripType.ROUND_TRIP:
            return_flight = flight.return_flight
            flight.return_search_fare = (
                return_flight.fare_for(fare_class)
                if fare_class else return_flight.economy_fare
            )
            flight.search_fare += flight.return_search_fare
            if return_flight.pk not in seen_return_ids:
                seen_return_ids.add(return_flight.pk)
                return_flight.search_fare = flight.return_search_fare
                return_flight.search_remaining_seats = flight.return_remaining_seats
                return_flight.search_outbound_id = flight.pk
                return_flight.search_pair_total = flight.search_fare
                return_rows.append(return_flight)
    for row in itinerary_rows:
        row['search_fare'] = (
            sum(
                (leg.fare_for(fare_class) for leg in row['legs']),
                Decimal('0'),
            )
            if fare_class
            else row['itinerary'].economy_fare
        )

    # Duffel contributes provider listings only.  These search results are not
    # inserted into local inventory and none of the booking/payment views call
    # Duffel's order or payment APIs.
    duffel_offers = []
    provider_error = ''
    provider_mode = os.getenv('DUFFEL_MODE', 'test').strip().lower()
    token_configured = bool(os.getenv('DUFFEL_ACCESS_TOKEN', '').strip())
    if search_submitted and not search_errors and not token_configured:
        provider_error = (
            'Automatic provider listings are not configured yet. Add a Duffel test token '
            'as DUFFEL_ACCESS_TOKEN in the server environment.')
    if search_submitted and not search_errors and token_configured:
        if origin_airport.isdigit() and destination_airport.isdigit():
            origin_record = Airport.objects.filter(pk=origin_airport).first()
            destination_record = Airport.objects.filter(pk=destination_airport).first()
            if origin_record and destination_record:
                if not origin_record.iata_code or not destination_record.iata_code:
                    provider_error = (
                        'Automatic provider search needs IATA airport codes for both airports.')
                else:
                    cabin_map = {
                        'ECONOMY': 'economy',
                        'PREMIUM_ECONOMY': 'premium_economy',
                        'BUSINESS': 'business',
                        'FIRST_CLASS': 'first',
                    }
                    try:
                        offers = search_offers(
                            origin_record.iata_code,
                            destination_record.iata_code,
                            dep.isoformat(),
                            passengers=passengers,
                            return_date=(ret.isoformat()
                                         if trip_type == Booking.TripType.ROUND_TRIP and ret
                                         else None),
                            cabin_class=cabin_map.get(fare_class, 'economy'),
                        )
                        duffel_offers = offer_rows(offers, provider_mode)
                        for row in duffel_offers:
                            try:
                                amount = Decimal(str(row['price']))
                            except (InvalidOperation, TypeError, ValueError):
                                amount = None
                            try:
                                expires_at = parse_datetime(row['expires_at']) if row['expires_at'] else None
                            except (TypeError, ValueError):
                                expires_at = None
                            FlightOfferSnapshot.objects.update_or_create(
                                provider='duffel', mode=provider_mode,
                                offer_id=row['id'],
                                defaults={
                                    'origin_code': origin_record.iata_code,
                                    'destination_code': destination_record.iata_code,
                                    'departure_date': dep,
                                    'return_date': (ret if trip_type == Booking.TripType.ROUND_TRIP else None),
                                    'passenger_count': passengers,
                                    'cabin_class': cabin_map.get(fare_class, 'economy'),
                                    'total_amount': amount,
                                    'currency': row['currency'][:3],
                                    'expires_at': expires_at,
                                    'retrieved_at': timezone.now(),
                                    'payload': row['payload'],
                                },
                            )
                    except LiveFlightSearchError as exc:
                        provider_error = str(exc)
        else:
            provider_error = (
                'Choose both a departure and destination airport to search provider listings.')

    # Search defaults and airport labels come from the active database records.
    origin_airport_object = (
        Airport.objects.filter(pk=origin_airport, status=Airport.Status.ACTIVE).first()
        if origin_airport.isdigit() else None
    )
    destination_airport_object = (
        Airport.objects.filter(pk=destination_airport, status=Airport.Status.ACTIVE).first()
        if destination_airport.isdigit() else None
    )

    requested_trip = (request.GET.get('trip_type') or 'ONE_WAY').strip()

    def _pretty_date(value):
        try:
            return date.fromisoformat(value).strftime('%b %d, %Y').replace(' 0', ' ')
        except ValueError:
            return value

    requested_flight_type = (request.GET.get('flight_type') or '').strip().upper()
    flight_type = (
        requested_flight_type
        if requested_flight_type in ('DOMESTIC', 'INTERNATIONAL')
        else 'DOMESTIC'
    )
    flight_type_labels = {'DOMESTIC': 'Domestic', 'INTERNATIONAL': 'International'}

    today = timezone.localdate()
    departure_default = departure_date or today.isoformat()
    return_default = return_date or (today + timedelta(days=3)).isoformat()
    airport_choices = list(Airport.objects.filter(
        status=Airport.Status.ACTIVE).exclude(iata_code='').values_list(
            'iata_code', 'city', 'airport_name', 'country'))
    known_codes = {row[0] for row in airport_choices if row[0]}
    for record in (origin_airport_object, destination_airport_object):
        if record and record.iata_code and record.iata_code not in known_codes:
            airport_choices.append((record.iata_code, record.city,
                                    record.airport_name, record.country))
            known_codes.add(record.iata_code)
    form_origin_code = (origin_airport_object.iata_code if origin_airport_object else '')
    form_destination_code = (destination_airport_object.iata_code if destination_airport_object else '')
    origin_label = (
        f"{origin_airport_object.city or origin_airport_object.airport_name} ({form_origin_code})"
        if origin_airport_object else (origin or 'Choose origin'))
    destination_label = (
        f"{destination_airport_object.city or destination_airport_object.airport_name} ({form_destination_code})"
        if destination_airport_object else (destination or 'Choose destination'))
    origin_country_label = origin_airport_object.country if origin_airport_object else ''
    search_defaults = {
        'origin_code': form_origin_code,
        'destination_code': form_destination_code,
        'origin_label': origin_label,
        'destination_label': destination_label,
        'departure_date': departure_default,
        'return_date': return_default,
        'departure_label': _pretty_date(departure_default),
        'return_label': _pretty_date(return_default),
        'trip_type': (
            'oneway' if requested_trip == 'ONE_WAY' else
            'multicity' if requested_trip == 'MULTI_CITY' else
            'round' if requested_trip == 'ROUND_TRIP' else ''),
        'flight_type': flight_type,
        'flight_type_label': flight_type_labels[flight_type],
        'origin_country': origin_country_label,
        'passengers': passengers,
        'today': timezone.localdate().isoformat(),
    }

    return render(request, 'airlines/list.html', {
        'flights': flights,
        'return_rows': return_rows,
        'is_round_trip_search': search_submitted and trip_type == Booking.TripType.ROUND_TRIP,
        'is_multicity_search': search_submitted and multicity_requested,
        'multi_city_legs': [leg for leg in multi_legs if leg.get('origin') or leg.get('destination')],
        'flight_type': flight_type,
        'flight_type_label': flight_type_labels[flight_type],
        'itinerary_rows': itinerary_rows,
        'badges': _result_badges(flights, itinerary_rows),
        'airline_logos': _result_logos(flights, itinerary_rows),
        'origin': origin,
        'destination': destination,
        'origin_airport': origin_airport,
        'destination_airport': destination_airport,
        'can_add_flight': can_create_flight(request.user),
        'origin_airport_object': origin_airport_object,
        'destination_airport_object': destination_airport_object,
        'airport_choices': airport_choices,
        'search_defaults': search_defaults,
        'filter_groups': _flight_filter_groups(flights, itinerary_rows),
        'origin_country': origin_country,
        'origin_province': origin_province,
        'origin_municipality': origin_municipality,
        'destination_country': destination_country,
        'destination_province': destination_province,
        'destination_municipality': destination_municipality,
        'trip_type': trip_type,
        'departure_date': departure_date,
        'return_date': return_date,
        'search_today': timezone.localdate().isoformat(),
        'fare_class': fare_class,
        'fare_class_choices': FARE_CLASS_CHOICES,
        'passengers': passengers,
        'search_errors': search_errors,
        'duffel_offers': duffel_offers,
        'duffel_mode': provider_mode,
        'duffel_search_error': provider_error,
        'duffel_search_configured': bool(
            os.getenv('DUFFEL_ACCESS_TOKEN', '').strip()),
        'results_count': len(flights) + len(itinerary_rows),
        'price_range': _search_price_range(flights, itinerary_rows),
    })


@manager_required
def manage(request):
    qs = Airline.objects.prefetch_related(
        'photos', 'aircrafts__aircraft_type__manufacturer', 'services',
        'flights__origin_airport', 'flights__destination_airport',
        'fleet_entries__aircraft_type__manufacturer', 'seat_layouts')
    airline_ids = _assigned_airline_ids_for_management(request)
    if airline_ids is not None:
        qs = qs.filter(pk__in=airline_ids)
    q = request.GET.get('q', '')
    status = request.GET.get('status', '')
    if q:
        qs = qs.filter(Q(airline_id__icontains=q) | Q(name__icontains=q))
    if status:
        qs = qs.filter(status=status)
    top_flight_count = (
        Airline.objects.annotate(managed_flight_count=Count('flights'))
        .order_by('-managed_flight_count')
        .values_list('managed_flight_count', flat=True)
        .first()
        or 0
    )
    for airline in qs:
        layouts = {
            layout.aircraft_type_id: layout
            for layout in airline.seat_layouts.all()
        }
        airline.management_models = [
            (entry, layouts.get(entry.aircraft_type_id))
            for entry in airline.fleet_entries.all()
        ]
        airline.is_top_airline = (
            top_flight_count > 0 and airline.flights.count() == top_flight_count
        )
        airline.has_international_routes = any(
            (flight.origin_airport.country if flight.origin_airport_id else flight.origin_country)
            and (flight.destination_airport.country if flight.destination_airport_id else flight.destination_country)
            and (flight.origin_airport.country if flight.origin_airport_id else flight.origin_country)
                != (flight.destination_airport.country if flight.destination_airport_id else flight.destination_country)
            for flight in airline.flights.all()
        )
    return render(request, 'airlines/manage.html', {
        'airlines': qs,
        'q': q,
        'status': status,
    })


def _airline_form_context(airline=None):
    fare_rules = None
    if airline is not None:
        fare_rules, _created = AirlineFareRule.objects.get_or_create(
            airline=airline)
    return {
        'airline': airline,
        'fare_rules': fare_rules,
        'fleet_types': _fleet_types(airline),
    }


@manager_required
def update_airline(request, airline_id):
    airline = get_object_or_404(
        Airline.objects.prefetch_related('photos', 'fleet_entries__aircraft_type'),
        pk=airline_id)
    if request.method == 'POST':
        delete_ids = request.POST.getlist('delete_photos')
        if request.FILES.get('logo') or request.POST.get('remove_logo'):
            messages.error(request, 'Airline logos are stored automatically and cannot be replaced or removed.')
            return redirect('airlines:update_airline', airline_id)
        if airline.photos.filter(pk__in=delete_ids, is_locked_logo=True).exists():
            messages.error(request, 'A saved airline logo is locked and cannot be deleted.')
            return redirect('airlines:update_airline', airline_id)
        try:
            photos = validate_establishment_photos(
                request.FILES.getlist('photos'),
                existing_count=airline.photos.filter(is_locked_logo=False).count(),
                delete_count=airline.photos.filter(pk__in=delete_ids).count(),
            )
        except ValidationError as exc:
            messages.error(request, ' '.join(exc.messages))
            return redirect('airlines:update_airline', airline_id)
        for field in ('name', 'contact_number', 'email', 'description', 'operating_info', 'status'):
            setattr(airline, field, request.POST.get(field) or getattr(airline, field))
        default_type = _post_pk(request, 'default_aircraft_type')
        if default_type is not None:
            # The fallback type for flights scheduled without an aircraft has to
            # be one this airline actually flies, or the flight would be sold a
            # cabin the airline does not operate.
            fleet = airline.fleet_entries.filter(
                aircraft_type_id=default_type, is_active=True).first()
            if fleet is None:
                messages.error(
                    request,
                    "The default aircraft type must be one of this airline's fleet types.")
            else:
                airline.default_aircraft_type = fleet.aircraft_type
        airline.save()
        from simulation.completion import record_establishment_task_event
        record_establishment_task_event(request.user, 'ESTABLISHMENT_UPDATED', airline)
        for image in photos:
            AirlinePhoto.objects.create(airline=airline, image=image, is_primary=False)
        for photo in airline.photos.filter(pk__in=delete_ids):
            delete_image_record(photo)
        # A flight is only bookable for the seats its layout has, and the layout
        # now comes from the airline's fleet, so changing the default type has to
        # re-seat the flights that have no aircraft of their own.
        for flight in airline.flights.filter(aircraft__isnull=True):
            flight.save()
        log_activity(request.user, "Updated airline", f"{airline.airline_id} - {airline.name}")
        messages.success(request, "Airline updated.")
        return redirect('airlines:manage')
    return render(request, 'airlines/form.html', _airline_form_context(airline))


@login_required
def airline_fare_rules(request, airline_id):
    if not request.user.is_system_admin:
        raise PermissionDenied
    airline = get_object_or_404(Airline, pk=airline_id)
    rule, _created = AirlineFareRule.objects.get_or_create(airline=airline)
    fields = (
        'adult_fare_percent', 'child_fare_percent',
        'infant_seat_fare_percent', 'infant_lap_fee',
        'tax_percent', 'additional_passenger_fee',
        'max_lap_infants_per_adult',
    )
    if request.method == 'POST':
        for field in fields:
            setattr(rule, field, request.POST.get(field, '').strip())
        rule.is_configured = request.POST.get('is_configured') == 'on'
        try:
            rule.full_clean()
        except ValidationError as exc:
            messages.error(request, ' '.join(exc.messages))
        else:
            rule.save()
            messages.success(request, f'Passenger fare rules saved for {airline.name}.')
            return redirect('airlines:airline_fare_rules', airline_id=airline.pk)
    return render(request, 'airlines/fare_rules_form.html', {
        'airline': airline,
        'fare_rules': rule,
    })


@manager_required
def airline_detail(request, airline_id):
    airline = get_object_or_404(
        Airline.objects.prefetch_related(
            'photos', 'services', 'flights__aircraft',
            'fleet_entries__aircraft_type__manufacturer',
            'aircrafts__aircraft_type__manufacturer',
            'aircrafts__seat_layout__aircraft_type__manufacturer',
        ),
        pk=airline_id)
    return render(request, 'airlines/detail.html', {
        'airline': airline,
        'fleet_entries': airline.fleet_entries.all(),
    })


def _query_pk(request, key):
    """Return the chosen id as a positive int, from the form or the query string.

    The dependent dropdowns re-render the page with the chosen airline / type in
    the query string, so a form has to read its selection from either place.
    None means "absent or garbage", which callers treat as "nothing selected".
    """
    value = (request.POST.get(key) or request.GET.get(key) or '').strip()
    return int(value) if value.isdigit() and int(value) else None


def _query_str(request, key):
    """A non-numeric form/query choice (e.g. the trip type) from either place."""
    return (request.POST.get(key) or request.GET.get(key) or '').strip()


def _fleet_types(airline, active_only=True):
    """The aircraft types an airline operates — the only ones it may ever show.

    This is the single place the airline -> aircraft-type relationship is read,
    so every dropdown in the admin interface narrows the same way.
    """
    if airline is None:
        return AircraftType.objects.none()
    entries = AirlineFleet.objects.filter(airline=airline)
    if active_only:
        entries = entries.filter(is_active=True)
    return (AircraftType.objects
            .filter(pk__in=entries.values_list('aircraft_type_id', flat=True))
            .select_related('manufacturer')
            .order_by('manufacturer__name', 'model_name'))


def _fleet_layouts(airline):
    """Every seat layout this airline flies, keyed by aircraft type id."""
    if airline is None:
        return {}
    return {layout.aircraft_type_id: layout for layout in
            SeatLayout.objects.filter(airline=airline)
            .select_related('aircraft_type__manufacturer')}


def _aircraft_form_context(airline, aircraft=None, selected_type=None):
    """Context for the aircraft form, with the airline's fleet as the choices.

    ``selected_type`` narrows the tail-number list further, so the form behaves
    as the dependent pair the requirement asks for: pick a type, and only that
    type's airframes are offered.
    """
    layouts = _fleet_layouts(airline)
    fleet_types = [t for t in _fleet_types(airline) if t.pk in layouts]
    return {
        'airline': airline,
        'aircraft': aircraft,
        'fleet_types': fleet_types,
        'fleet_layouts': layouts,
        'aircrafts': (airline.aircrafts.filter(aircraft_type_id=selected_type)
                      if selected_type else airline.aircrafts.none()),
        'selected_type': selected_type,
    }


@manager_required
def add_aircraft(request, airline_id):
    airline = get_object_or_404(
        Airline.objects.prefetch_related('fleet_entries__aircraft_type__manufacturer'),
        pk=airline_id)
    selected_type = _query_pk(request, 'aircraft_type')
    layouts = _fleet_layouts(airline)
    fleet_types = [t for t in _fleet_types(airline) if t.pk in layouts]
    if not fleet_types:
        messages.error(
            request, f"{airline.name} has no fleet types configured yet. "
                     "Add aircraft types to the airline's fleet first.")
        return redirect('airlines:airline_fleet', airline.pk)
    if request.method == 'POST':
        tail_number = request.POST.get('tail_number', '').strip().upper()
        aircraft_type = AircraftType.objects.filter(pk=selected_type).first()
        # The layout is never chosen by hand: the type the manager picked in this
        # airline's fleet decides which cabin this airframe is fitted out with.
        layout = layouts.get(selected_type)
        if aircraft_type is None or layout is None:
            messages.error(request, "Choose an aircraft type from this airline's fleet.")
        elif not tail_number:
            messages.error(request, "Tail number is required.")
        elif Aircraft.objects.filter(tail_number=tail_number).exists():
            messages.error(request, f"Tail number '{tail_number}' is already registered.")
        else:
            aircraft = Aircraft(airline=airline, aircraft_type=aircraft_type,
                                seat_layout=layout, tail_number=tail_number,
                                status=request.POST.get('status', Aircraft.Status.AVAILABLE),
                                seating_capacity=layout.total_capacity)
            try:
                aircraft.full_clean(exclude=['aircraft_id'])
            except ValidationError as exc:
                messages.error(request, '; '.join(exc.messages))
            else:
                aircraft.save()
                log_activity(request.user, "Added aircraft",
                             f"{aircraft.aircraft_id} - {tail_number}")
                messages.success(
                    request,
                    f"Aircraft {aircraft.aircraft_id} ({tail_number}) added with the "
                    f"{layout.seat_map} / {layout.total_capacity}-seat "
                    f"{aircraft_type.label} layout.")
                return redirect('airlines:airline_detail', airline.id)
    return render(request, 'airlines/aircraft_form.html',
                  _aircraft_form_context(airline, selected_type=selected_type))


@manager_required
def update_aircraft(request, aircraft_id):
    aircraft = get_object_or_404(
        Aircraft.objects.select_related('airline', 'aircraft_type__manufacturer',
                                        'seat_layout__aircraft_type__manufacturer'),
        pk=aircraft_id)
    airline = aircraft.airline
    selected_type = _query_pk(request, 'aircraft_type') or aircraft.aircraft_type_id
    layouts = _fleet_layouts(airline)
    if request.method == 'POST':
        tail_number = request.POST.get('tail_number', '').strip().upper()
        duplicate = (Aircraft.objects.filter(tail_number=tail_number)
                     .exclude(pk=aircraft.pk).exists()) if tail_number else False
        layout = layouts.get(selected_type)
        aircraft_type = AircraftType.objects.filter(pk=selected_type).first()
        if not tail_number:
            messages.error(request, "Tail number is required.")
        elif duplicate:
            messages.error(request, f"Tail number '{tail_number}' is already registered.")
        elif aircraft_type is None or layout is None:
            messages.error(request, "Choose an aircraft type from this airline's fleet.")
        else:
            aircraft.aircraft_type = aircraft_type
            aircraft.seat_layout = layout
            aircraft.tail_number = tail_number
            aircraft.status = request.POST.get('status') or aircraft.status
            aircraft.seating_capacity = layout.total_capacity
            try:
                aircraft.full_clean(exclude=['aircraft_id'])
            except ValidationError as exc:
                messages.error(request, '; '.join(exc.messages))
            else:
                aircraft.save()
                # A flight renders its aircraft's cabin, so re-fitting this
                # airframe has to re-seat every flight it operates.  Seats
                # already sold are never dropped, only raised.
                for flight in aircraft.flights.all():
                    flight.save()
                log_activity(request.user, "Updated aircraft",
                             f"{aircraft.aircraft_id} - {aircraft.tail_number}")
                messages.success(request, "Aircraft updated.")
                return redirect('airlines:airline_detail', aircraft.airline_id)
    return render(request, 'airlines/aircraft_form.html',
                  _aircraft_form_context(airline, aircraft=aircraft,
                                         selected_type=selected_type))


@manager_required
def airline_fleet(request, airline_id):
    """An airline's fleet: which aircraft types it operates, and its seat maps.

    Adding a type here is what makes it appear in the aircraft and flight
    dropdowns; removing one takes it out of both.  Aircraft and flights already
    on the type are kept — only the type's availability changes.
    """
    airline = get_object_or_404(
        Airline.objects.prefetch_related('photos', 'fleet_entries__aircraft_type__manufacturer'),
        pk=airline_id)
    layouts = _fleet_layouts(airline)

    if request.method == 'POST':
        action = request.POST.get('action')
        type_id = _post_pk(request, 'aircraft_type')
        entry = AirlineFleet.objects.filter(airline=airline, aircraft_type_id=type_id).first()
        if action == 'add':
            aircraft_type = AircraftType.objects.filter(pk=type_id, is_active=True).first()
            if aircraft_type is None:
                messages.error(request, "Choose an aircraft type to add to the fleet.")
            elif entry is not None:
                messages.warning(request, f"{aircraft_type.label} is already in the fleet.")
            else:
                first = not airline.fleet_entries.exists()
                AirlineFleet.objects.create(airline=airline, aircraft_type=aircraft_type,
                                            is_primary=first)
                if not layouts.get(aircraft_type.pk):
                    _create_default_layout(airline, aircraft_type)
                if first:
                    airline.default_aircraft_type = aircraft_type
                    airline.save(update_fields=['default_aircraft_type'])
                log_activity(request.user, "Added fleet type",
                             f"{airline.name} · {aircraft_type.label}")
                messages.success(request, f"{aircraft_type.label} added to {airline.name}'s fleet.")
        elif action == 'remove':
            # Retiring, not deleting: the type leaves the dropdowns but the
            # aircraft and flights already on it are left alone, so an
            # in-progress schedule is never stranded by a fleet change.
            if entry is None:
                messages.error(request, "That type is not in this airline's fleet.")
            else:
                entry.is_active = False
                entry.save(update_fields=['is_active'])
                log_activity(request.user, "Updated fleet",
                             f"{airline.name} · {entry.aircraft_type.label}")
                messages.success(
                    request,
                    f"{entry.aircraft_type.label} retired from {airline.name}'s fleet.")
        elif action == 'restore':
            if entry is None:
                messages.error(request, "That type is not in this airline's fleet.")
            else:
                entry.is_active = True
                entry.save(update_fields=['is_active'])
                log_activity(request.user, "Updated fleet",
                             f"{airline.name} · {entry.aircraft_type.label}")
                messages.success(request, f"{entry.aircraft_type.label} restored.")
        elif action == 'delete':
            # A hard delete is only safe once nothing is flying the type, and
            # the seat layout goes with it.
            if entry is None:
                messages.error(request, "That type is not in this airline's fleet.")
            elif airline.aircrafts.filter(aircraft_type=entry.aircraft_type).exists():
                messages.error(
                    request,
                    f"{entry.aircraft_type.label} still has aircraft registered. "
                    "Retire the type instead of deleting it.")
            else:
                label = entry.aircraft_type.label
                entry.delete()
                log_activity(request.user, "Deleted fleet type",
                             f"{airline.name} · {label}")
                messages.success(request, f"{label} removed from {airline.name}'s fleet.")

        elif action == 'primary':
            if entry is None:
                messages.error(request, "That type is not in this airline's fleet.")
            else:
                for other in airline.fleet_entries.all():
                    other.is_primary = (other.pk == entry.pk)
                    other.save(update_fields=['is_primary'])
                airline.default_aircraft_type = entry.aircraft_type
                airline.save(update_fields=['default_aircraft_type'])
                messages.success(
                    request,
                    f"{entry.aircraft_type.label} is now {airline.name}'s default type.")
        return redirect('airlines:airline_fleet', airline.pk)

    # One dict per row so the template reads a plain table instead of walking
    # related objects and looking a layout up by key.
    rows = []
    for entry in airline.fleet_entries.select_related('aircraft_type__manufacturer'):
        rows.append({
            'entry': entry,
            'type': entry.aircraft_type,
            'layout': layouts.get(entry.aircraft_type_id),
            'aircraft_count': airline.aircrafts.filter(
                aircraft_type=entry.aircraft_type).count(),
        })
    return render(request, 'airlines/fleet.html', {
        'airline': airline,
        'fleet_entries': rows,
        'available_types': AircraftType.objects.filter(is_active=True),
        'in_fleet_ids': {r['entry'].aircraft_type_id for r in rows},
    })


def _create_default_layout(airline, aircraft_type):
    """Give a newly added fleet type a cabin to fly.

    The spec comes from the aircraft type's body class, so the new type is
    immediately bookable instead of blocking every flight until a manager edits
    cabins by hand.
    """
    from airlines.fleet_data import FALLBACK_SPECS, write_layout
    from airlines.seat_catalog import (
        apply_configured_seat_row_types, apply_default_seat_types,
    )

    layout = write_layout(SeatLayout, Cabin, Seat, airline, aircraft_type,
                          FALLBACK_SPECS.get(aircraft_type.body_class, 'NARROW_180'))
    apply_default_seat_types(layout)
    apply_configured_seat_row_types(layout)
    return layout


def _parse_cabin_specs(request):
    specs = []
    for fare_class, label in FARE_CLASS_CHOICES:
        blocks_raw = (request.POST.get(f'blocks_{fare_class}') or '').strip()
        rows_raw = (request.POST.get(f'rows_{fare_class}') or '').strip()
        if not blocks_raw and not rows_raw:
            continue
        if not re.fullmatch(r'\d+(?:-\d+)*', blocks_raw):
            raise ValueError(f"{label}: use blocks such as 3-3 or 1-2-1.")
        blocks = [int(part) for part in blocks_raw.split('-')]
        if len(blocks) > 6 or any(width < 1 or width > 10 for width in blocks):
            raise ValueError(f"{label}: each block must be between 1 and 10 seats.")
        try:
            rows = int(rows_raw)
        except (TypeError, ValueError):
            raise ValueError(f"{label}: enter a whole number of rows.")
        if rows < 1 or rows > 100:
            raise ValueError(f"{label}: rows must be between 1 and 100.")
        specs.append((fare_class, blocks, rows))
    if not specs:
        raise ValueError("Configure at least one cabin.")
    if sum(rows * sum(blocks) for _, blocks, rows in specs) > 1000:
        raise ValueError("A layout cannot hold more than 1000 seats.")
    return specs


def _layout_booked_seats(layout):
    flights = Flight.objects.filter(
        Q(aircraft__seat_layout=layout) |
        Q(aircraft__isnull=True, airline=layout.airline,
          airline__default_aircraft_type=layout.aircraft_type))
    occupied = Booking.BookingSeat.objects.filter(
        Q(booking__flight__in=flights) |
        Q(booking__return_flight__in=flights) |
        Q(flight__in=flights)
    ).exclude(
        booking__status__in=[Booking.Status.CANCELLED, Booking.Status.DECLINED]
    ).exclude(seat_number='')
    return set(occupied.values_list('seat_number', flat=True))


def _save_cabin_specs(layout, specs):
    existing = {
        seat.seat_number: (seat.seat_type_id, seat.price_override,
                           seat.is_available)
        for seat in layout.seats.all()
    }
    markers = derive_markers(specs)
    total_capacity = sum(rows * sum(blocks) for _, blocks, rows in specs)

    booked = _layout_booked_seats(layout)
    new_numbers = set()
    first_row = 1
    for fare_class, blocks, rows in specs:
        for row_number, letter, _, _ in iter_seats([(fare_class, blocks, rows)]):
            new_numbers.add('%d%s' % (first_row + row_number - 1, letter))
        first_row += rows
    missing = sorted(booked - new_numbers)
    if missing:
        raise ValueError(
            "These seats already have passengers and cannot be removed: "
            + ', '.join(missing[:12])
            + ('…' if len(missing) > 12 else ''))

    with transaction.atomic():
        layout.cabins.all().delete()
        batch = []
        first_row = 1
        for position, (fare_class, blocks, rows) in enumerate(specs):
            cabin = Cabin.objects.create(
                seat_layout=layout, fare_class=fare_class,
                position=position, blocks=list(blocks), rows=rows)
            for row_number, letter, seat_position_kind, _ in iter_seats(
                    [(fare_class, blocks, rows)]):
                batch.append(Seat(
                    seat_layout=layout, cabin=cabin,
                    row_number=first_row + row_number - 1,
                    letter=letter,
                    seat_number='%d%s' % (first_row + row_number - 1, letter),
                    position=seat_position_kind))
            first_row += rows
        Seat.objects.bulk_create(batch)
        layout.seat_map = seat_map_label(specs)
        layout.exit_rows = markers['exit_rows']
        layout.lavatory_rows = markers['lavatory_rows']
        layout.galley_positions = markers['galley_positions']
        layout.total_capacity = total_capacity
        layout.save(update_fields=[
            'seat_map', 'exit_rows', 'lavatory_rows', 'galley_positions',
            'total_capacity'])
        apply_default_seat_types(layout)

        preserved = []
        for seat in layout.seats.filter(seat_number__in=existing):
            type_id, price_override, is_available = existing[seat.seat_number]
            changed = False
            if type_id is not None and seat.seat_type_id != type_id:
                seat.seat_type_id = type_id
                changed = True
            if price_override is not None and seat.price_override != price_override:
                seat.price_override = price_override
                changed = True
            if seat.is_available != is_available:
                seat.is_available = is_available
                changed = True
            if changed:
                preserved.append(seat)
        if preserved:
            Seat.objects.bulk_update(
                preserved, ['seat_type', 'price_override', 'is_available'],
                batch_size=500)
        apply_configured_seat_row_types(layout)
        Aircraft.objects.filter(seat_layout=layout).update(
            seating_capacity=total_capacity)
    return total_capacity


def _seat_layout_editor_context(layout):
    cabins = list(layout.cabins.order_by('position'))
    seats = list(layout.seats.select_related('cabin', 'seat_type')
                 .order_by('row_number', 'letter'))
    seats_by_cabin = {}
    for seat in seats:
        seats_by_cabin.setdefault(seat.cabin_id, {}).setdefault(
            seat.row_number, []).append(seat)

    cabin_rows = []
    for cabin in cabins:
        rows = []
        for row_number, row_seats in seats_by_cabin.get(cabin.pk, {}).items():
            rows.append({'number': row_number, 'seats': row_seats})
        cabin_rows.append({
            'cabin': cabin,
            'rows': rows,
            'seat_count': sum(len(row['seats']) for row in rows),
        })

    existing = {cabin.fare_class: cabin for cabin in cabins}
    cabin_form_rows = []
    for fare_class, label in FARE_CLASS_CHOICES:
        cabin = existing.get(fare_class)
        cabin_form_rows.append({
            'code': fare_class,
            'label': CABIN_LABELS.get(fare_class, label),
            'blocks': '-'.join(str(block) for block in cabin.blocks) if cabin else '',
            'rows': cabin.rows if cabin else '',
        })

    return {
        'layout': layout,
        'cabin_rows': cabin_rows,
        'cabin_form_rows': cabin_form_rows,
        'seat_types': SeatType.objects.all().order_by('name'),
    }


@manager_required
def seat_layout_editor(request, airline_id, aircraft_type_id):
    airline = get_object_or_404(Airline, pk=airline_id)
    aircraft_type = get_object_or_404(
        AircraftType.objects.select_related('manufacturer'), pk=aircraft_type_id)
    get_object_or_404(AirlineFleet, airline=airline, aircraft_type=aircraft_type)
    layout = (SeatLayout.objects.select_related('airline', 'aircraft_type')
              .filter(airline=airline, aircraft_type=aircraft_type).first())
    if layout is None:
        layout = _create_default_layout(airline, aircraft_type)
    ensure_seat_types()

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'cabins':
            try:
                specs = _parse_cabin_specs(request)
                capacity = _save_cabin_specs(layout, specs)
            except ValueError as exc:
                messages.error(request, str(exc))
            else:
                log_activity(request.user, "Updated seat layout",
                             f"{layout.label} ({capacity} seats)")
                messages.success(
                    request, f"{layout.name} updated to {capacity} seats.")
                return redirect('airlines:seat_layout_editor', airline.pk,
                                aircraft_type.pk)
        elif action == 'seat_type':
            type_id = request.POST.get('seat_type_id') or ''
            name = (request.POST.get('name') or '').strip()
            code = (request.POST.get('code') or '').strip()
            description = (request.POST.get('description') or '').strip()
            color = (request.POST.get('color') or '').strip() or '#e5e7eb'
            is_active = request.POST.get('is_active') == '1'
            try:
                price = Decimal(request.POST.get('default_price') or '0')
            except (InvalidOperation, TypeError, ValueError):
                messages.error(request, "Enter a valid seat-type price.")
            else:
                if not name:
                    messages.error(request, "Give the seat type a name.")
                elif price < 0:
                    messages.error(request, "Seat-type prices cannot be negative.")
                else:
                    seat_type = (SeatType.objects.filter(pk=type_id).first()
                                 if type_id else None)
                    if seat_type is None:
                        slug = slugify(code or name)
                        if not slug:
                            messages.error(request, "Enter a valid seat-type code.")
                            slug = None
                        elif SeatType.objects.filter(code=slug).exists():
                            messages.error(
                                request, f"A seat type with code '{slug}' already exists.")
                            slug = None
                        if slug:
                            seat_type = SeatType(code=slug)
                    if seat_type is not None:
                        seat_type.name = name
                        seat_type.description = description
                        seat_type.default_price = price
                        seat_type.color = color
                        seat_type.is_active = is_active
                        try:
                            seat_type.full_clean()
                        except ValidationError as exc:
                            messages.error(request, '; '.join(exc.messages))
                        else:
                            seat_type.save()
                            log_activity(
                                request.user, "Saved seat type", seat_type.name)
                            messages.success(
                                request, f"Seat type '{seat_type.name}' saved.")
                            return redirect(
                                'airlines:seat_layout_editor', airline.pk,
                                aircraft_type.pk)
        elif action == 'bulk_seats':
            seat_ids = request.POST.getlist('seats')
            seats = layout.seats.filter(pk__in=seat_ids)
            if not seats.exists():
                messages.error(request, "Select at least one seat.")
            else:
                updates = {}
                error = False
                type_id = request.POST.get('seat_type_id') or ''
                if request.POST.get('clear_seat_type') == '1':
                    updates['seat_type_id'] = None
                elif type_id:
                    seat_type = SeatType.objects.filter(pk=type_id).first()
                    if seat_type is None:
                        messages.error(request, "Choose a valid seat type.")
                        error = True
                    else:
                        updates['seat_type_id'] = seat_type.pk
                raw_price = (request.POST.get('price_override') or '').strip()
                if not error:
                    try:
                        if raw_price:
                            price = Decimal(raw_price)
                            if price < 0:
                                raise InvalidOperation
                            updates['price_override'] = price
                        elif request.POST.get('clear_price') == '1':
                            updates['price_override'] = None
                    except (InvalidOperation, TypeError, ValueError):
                        messages.error(request, "Enter a valid non-negative seat price.")
                        error = True
                if not error:
                    availability = request.POST.get('availability')
                    if availability in ('0', '1'):
                        updates['is_available'] = availability == '1'
                    if updates:
                        count = seats.count()
                        seats.update(**updates)
                        log_activity(
                            request.user, "Updated seats",
                            f"{layout.label}: {count} seat(s)")
                        messages.success(
                            request, f"Updated {count} seat(s) on {layout.name}.")
                        return redirect(
                            'airlines:seat_layout_editor', airline.pk,
                            aircraft_type.pk)

    return render(request, 'airlines/seat_layout_editor.html',
                  _seat_layout_editor_context(layout))


@manager_required
def aircrafts(request):
    qs = Aircraft.objects.select_related(
        'airline', 'aircraft_type__manufacturer', 'seat_layout').prefetch_related('airline__photos')
    airline_ids = _assigned_airline_ids_for_management(request)
    airlines = Airline.objects.prefetch_related('photos')
    if airline_ids is not None:
        qs = qs.filter(airline_id__in=airline_ids)
        airlines = airlines.filter(pk__in=airline_ids)
    q = request.GET.get('q', '')
    airline = request.GET.get('airline', '')
    aircraft_type = request.GET.get('type', '')
    status = request.GET.get('status', '')
    min_capacity = request.GET.get('min_capacity', '')
    if q:
        qs = qs.filter(Q(aircraft_id__icontains=q) | Q(tail_number__icontains=q)
                       | Q(aircraft_type__model_name__icontains=q)
                       | Q(aircraft_type__manufacturer__name__icontains=q))
    if airline:
        qs = qs.filter(airline_id=airline)
    if aircraft_type:
        qs = qs.filter(aircraft_type_id=aircraft_type)
    if status:
        qs = qs.filter(status=status)
    if min_capacity:
        qs = qs.filter(seating_capacity__gte=int(min_capacity))
    return render(request, 'airlines/aircrafts.html', {
        'aircrafts': qs,
        'airlines': airlines,
        'aircraft_types': AircraftType.objects.select_related('manufacturer'),
        'q': q, 'airline': airline, 'type': aircraft_type,
        'status': status, 'min_capacity': min_capacity,
    })


@manager_required
def aircraft_detail(request, aircraft_id):
    aircraft = get_object_or_404(
        Aircraft.objects.select_related(
            'airline', 'aircraft_type__manufacturer',
            'seat_layout__aircraft_type__manufacturer').prefetch_related('flights'),
        pk=aircraft_id)
    return render(request, 'airlines/aircraft_detail.html', {'aircraft': aircraft})


@manager_required
def fleet_api(request, airline_id):
    """JSON for the dependent aircraft-type / aircraft dropdowns.

    The admin forms also work without JavaScript by re-rendering the page, so
    this endpoint is the faster path rather than the only path: it returns the
    types the airline operates, each with the tail numbers already registered
    against it and the seat layout that type flies.
    """
    airline = get_object_or_404(Airline, pk=airline_id)
    layouts = _fleet_layouts(airline)
    types = []
    for aircraft_type in _fleet_types(airline):
        layout = layouts.get(aircraft_type.pk)
        if layout is None:
            continue
        types.append({
            'id': aircraft_type.pk,
            'label': aircraft_type.label,
            'body_class': aircraft_type.get_body_class_display(),
            'seat_layout': {
                'id': layout.pk,
                'name': layout.name,
                'seat_map': layout.seat_map,
                'capacity': layout.total_capacity,
                'cabins': [
                    {'key': cabin.fare_class, 'label': cabin.label,
                     'seat_map': cabin.seat_map, 'rows': cabin.rows,
                     'seats': cabin.seat_count}
                    for cabin in layout.cabins.all()
                ],
            },
            'aircraft': [
                {'id': a.pk, 'tail_number': a.tail_number, 'status': a.status,
                 'status_display': a.get_status_display()}
                for a in airline.aircrafts.filter(aircraft_type=aircraft_type)
            ],
        })
    return JsonResponse({'airline': {'id': airline.pk, 'name': airline.name},
                         'aircraft_types': types})


@manager_required
def add_service(request, airline_id):
    airline = get_object_or_404(Airline, pk=airline_id)
    if request.method == 'POST':
        service = Service.objects.create(
            airline=airline,
            name=request.POST.get('name'),
            description=request.POST.get('description', ''),
            rate=request.POST.get('rate') or 0,
            operating_hours=request.POST.get('operating_hours', ''),
            status=request.POST.get('status', Service.ServiceStatus.ACTIVE),
        )
        log_activity(request.user, "Added airline service", f"{service.service_id} - {service.name}")
        messages.success(request, f"Service {service.service_id} ({service.name}) added.")
        return redirect('airlines:airline_detail', airline.id)
    return render(request, 'airlines/service_form.html', {'airline': airline, 'service': None})


@manager_required
def update_service(request, service_id):
    service = get_object_or_404(Service, pk=service_id)
    if request.method == 'POST':
        for field in ('name', 'description', 'rate', 'operating_hours', 'status'):
            setattr(service, field, request.POST.get(field) or getattr(service, field))
        service.save()
        log_activity(request.user, "Updated airline service", f"{service.service_id} - {service.name}")
        messages.success(request, "Service updated.")
        return redirect('airlines:airline_detail', service.airline_id)
    return render(request, 'airlines/service_form.html', {'airline': service.airline, 'service': service})


@manager_required
def services(request):
    qs = Service.objects.select_related('airline').prefetch_related('airline__photos')
    airline_ids = _assigned_airline_ids_for_management(request)
    airlines = Airline.objects.prefetch_related('photos')
    if airline_ids is not None:
        qs = qs.filter(airline_id__in=airline_ids)
        airlines = airlines.filter(pk__in=airline_ids)
    q = request.GET.get('q', '')
    airline = request.GET.get('airline', '')
    status = request.GET.get('status', '')
    if q:
        qs = qs.filter(Q(service_id__icontains=q) | Q(name__icontains=q))
    if airline:
        qs = qs.filter(airline_id=airline)
    if status:
        qs = qs.filter(status=status)
    return render(request, 'airlines/services.html', {
        'services': qs,
        'airlines': airlines,
        'q': q, 'airline': airline, 'status': status,
    })


@manager_required
def service_detail(request, service_id):
    service = get_object_or_404(
        Service.objects.select_related('airline').prefetch_related('bookings'),
        pk=service_id)
    return render(request, 'airlines/service_detail.html', {'service': service})


@manager_required
def flights(request):
    qs = (Flight.objects
          .select_related('airline', 'aircraft', 'origin_airport', 'destination_airport')
          .prefetch_related('airline__photos'))
    airline_ids = _assigned_airline_ids_for_management(request)
    airlines = Airline.objects.prefetch_related('photos')
    if airline_ids is not None:
        qs = qs.filter(airline_id__in=airline_ids)
        airlines = airlines.filter(pk__in=airline_ids)
    q = request.GET.get('q', '')
    airline = request.GET.get('airline', '')
    status = request.GET.get('status', '')
    classification = normalize_route_scope(request.GET.get('classification'))
    date_from = request.GET.get('date_from', '')
    date_to = request.GET.get('date_to', '')
    if q:
        qs = qs.filter(Q(flight_number__icontains=q) | Q(origin__icontains=q) | Q(destination__icontains=q)
                       | Q(origin_country__icontains=q) | Q(origin_province__icontains=q) | Q(origin_municipality__icontains=q)
                       | Q(destination_country__icontains=q) | Q(destination_province__icontains=q) | Q(destination_municipality__icontains=q)
                       | Q(origin_airport__airport_name__icontains=q) | Q(origin_airport__iata_code__icontains=q)
                       | Q(destination_airport__airport_name__icontains=q) | Q(destination_airport__iata_code__icontains=q))
    if airline:
        qs = qs.filter(airline_id=airline)
    if status:
        qs = qs.filter(status=status)
    if classification:
        qs = qs.filter(flight_classification=classification)
    if date_from:
        from_dt = _parse_dt(date_from)
        if from_dt:
            qs = qs.filter(departure_time__date__gte=from_dt.date())
    if date_to:
        to_dt = _parse_dt(date_to)
        if to_dt:
            qs = qs.filter(departure_time__date__lte=to_dt.date())
    return render(request, 'airlines/flights.html', {
        'flights': qs,
        'airlines': airlines,
        'q': q, 'airline': airline, 'status': status,
        'classification': classification,
        'classification_choices': ROUTE_SCOPE_CHOICES,
        'date_from': date_from, 'date_to': date_to,
        'can_add_flight': can_create_flight(request.user),
    })


def _assigned_airline_ids_for_management(request):
    user = request.user
    if user.is_staff or set(effective_role_keys(user)).intersection(FULL_ACCESS_TYPES):
        return None
    if 'AIRLINE_OWNER' in owner_role_keys(user):
        return None

    assignment = getattr(request, 'active_simulation_assignment', None)
    if assignment is not None:
        establishment = assignment.establishment
        if establishment and establishment.type == 'AIRLINE' and establishment.entity_id:
            return {establishment.entity_id}
        return set()

    from simulation.models import SimulationRoleAssignment

    return set(
        SimulationRoleAssignment.objects.filter(
            student=user,
            status=SimulationRoleAssignment.AssignmentStatus.ACTIVE,
            establishment__type='AIRLINE',
            establishment__entity_id__isnull=False,
        ).values_list('establishment__entity_id', flat=True)
    )


def _post_pk(request, key):
    """Return the posted id as a positive int, or None when absent/garbage."""
    value = (request.POST.get(key) or '').strip()
    return int(value) if value.isdigit() and int(value) else None


def _active_airlines_unique_names():
    """Return one active airline per displayed name for airline selectors."""
    airlines = Airline.objects.filter(
        status=Airline.Status.ACTIVE
    ).order_by('name', 'pk').prefetch_related('photos')
    unique = []
    seen_names = set()
    for airline in airlines:
        normalized_name = ' '.join(airline.name.split()).casefold()
        if normalized_name and normalized_name not in seen_names:
            seen_names.add(normalized_name)
            unique.append(airline)
    return unique


def _posted_seat_type_prices(request, prefix, errors):
    """Read optional per-flight prices for known seat types."""
    prices = {}
    max_price = Decimal('99999999.99')
    for seat_type in SeatType.objects.all():
        raw = (request.POST.get(f'{prefix}seat_type_price_{seat_type.code}')
               or '').strip().replace(',', '')
        if not raw:
            continue
        try:
            price = Decimal(raw)
            if not price.is_finite() or price < 0 or price > max_price:
                raise InvalidOperation
        except (InvalidOperation, TypeError, ValueError):
            errors.append(
                f"Enter a valid non-negative price for {seat_type.name} seats.")
            continue
        prices[seat_type.code] = format(price.quantize(Decimal('0.01')), 'f')
    return prices


def _seat_type_price_rows(seat_types, flight=None, posted_data=None, prefix=''):
    """Build flight-form fields while preserving posted or saved prices."""
    existing = getattr(flight, 'seat_type_prices', {}) or {}
    rows = []
    for seat_type in seat_types:
        field_name = f'{prefix}seat_type_price_{seat_type.code}'
        value = (posted_data.get(field_name, existing.get(seat_type.code, ''))
                 if posted_data is not None
                 else existing.get(seat_type.code, ''))
        rows.append({'seat_type': seat_type, 'field_name': field_name,
                     'value': value})
    return rows


def _flight_form_context(airline=None, flight=None, airline_fixed=False,
                         aircraft_type=None, return_aircraft_type=None,
                         trip_type=None, flight_classification=None,
                         posted_data=None):
    """Context for the flight form, scoped to the chosen airline's fleet.

    The aircraft list is the airline's own — an Emirates airframe can never be
    offered on a Cebu Pacific flight — and the type dropdown narrows it further,
    so the form reads as the dependent pair the requirement describes.  The same
    list backs both legs, because a round trip is flown by the same operator and
    the browser filters it to the type each leg selects.
    """
    return_leg = None
    if flight is not None:
        airline = flight.airline
        airline_fixed = True
        if flight.aircraft_id:
            aircraft_type = aircraft_type or flight.aircraft.aircraft_type_id
        return_leg = flight.return_flight
        if return_leg is None and return_aircraft_type is None:
            return_aircraft_type = aircraft_type
        trip_type = flight.trip_type
        if flight_classification is None:
            flight_classification = flight.flight_classification
    elif trip_type not in (Flight.TripType.ONE_WAY, Flight.TripType.ROUND_TRIP):
        trip_type = Flight.TripType.ONE_WAY
    flight_classification = normalize_route_scope(flight_classification)
    if airline is None:
        aircrafts = Aircraft.objects.none()
    elif flight is None:
        aircrafts = airline.aircrafts.filter(status=Aircraft.Status.AVAILABLE)
    else:
        # Keep the aircraft already on this flight selectable, even if it has
        # since been marked as assigned to another flight.
        keep = Q(status=Aircraft.Status.AVAILABLE)
        if flight.aircraft_id:
            keep |= Q(pk=flight.aircraft_id)
        if return_leg is not None and return_leg.aircraft_id:
            keep |= Q(pk=return_leg.aircraft_id)
        aircrafts = airline.aircrafts.filter(keep)
    layouts = _fleet_layouts(airline)
    types = [t for t in _fleet_types(airline) if t.pk in layouts]
    seat_types = list(SeatType.objects.all().order_by('name'))
    return {
        'airline': airline,
        'airline_fixed': airline_fixed,
        'airlines': _active_airlines_unique_names(),
        'aircrafts': aircrafts.select_related(
            'aircraft_type__manufacturer', 'seat_layout'
        ).prefetch_related('seat_layout__cabins'),
        'aircraft_types': types,
        'fleet_layouts': layouts,
        'selected_type': aircraft_type,
        'return_selected_type': return_aircraft_type,
        'trip_type': trip_type,
        'flight_classification': flight_classification,
        'flight': flight,
        'return_leg': return_leg,
        'seat_types': seat_types,
        'outbound_seat_price_rows': _seat_type_price_rows(
            seat_types, flight=flight, posted_data=posted_data),
        'return_seat_price_rows': _seat_type_price_rows(
            seat_types, flight=return_leg, posted_data=posted_data,
            prefix='return_'),
        'default_baggage_rate': DEFAULT_BAGGAGE_RATE,
    }


NO_AIRCRAFT = '__none__'


def _posted_aircraft(request, prefix, airline):
    """The aircraft posted for one leg, only if it really belongs to the airline.

    The dropdown is airline-scoped, but a POST is not, so the relationship is
    re-checked here — an airframe from another carrier can never be smuggled onto
    a flight just by forging a hidden field.

    ``None`` is returned for "no airframe" and for a value that failed the checks;
    :func:`_resolve_leg` needs to tell those apart, so the raw value is inspected
    there via :data:`NO_AIRCRAFT` for the explicit "leave this leg unassigned"
    choice that a round trip needs (its return leg may reuse the departure airframe
    or deliberately fly a different one, or stay unscheduled like any other).
    """
    value = (request.POST.get(prefix + 'aircraft') or '').strip()
    if not value or value == NO_AIRCRAFT:
        return None
    aircraft = Aircraft.objects.select_related(
        'seat_layout', 'aircraft_type').filter(pk=value).first()
    if aircraft is None:
        return None
    if airline is not None and aircraft.airline_id != airline.pk:
        return None
    return aircraft


def _posted_flight_classification(request):
    return normalize_route_scope(request.POST.get('flight_classification'))


def _validate_flight_classification(request, legs, errors):
    classification = _posted_flight_classification(request)
    if not classification:
        errors.append(
            "Flight classification is required. Choose Domestic or International.")
        return ''

    route_scope = route_scope_for_legs(legs)
    if not route_scope:
        errors.append(
            "Flight classification cannot be verified until every airport on "
            "the route has country data.")
        return classification
    if classification != route_scope:
        expected = dict(ROUTE_SCOPE_CHOICES)[route_scope]
        errors.append(
            f"This route is {expected.lower()}, so its flight classification "
            f"must be {expected}.")
    return classification


def _posted_leg_datetime(request, prefix, field):
    """Read the visible date/time controls, falling back to the legacy field."""
    date_key = f'{prefix}{field}_date'
    clock_key = f'{prefix}{field}_clock'
    if date_key in request.POST or clock_key in request.POST:
        day = (request.POST.get(date_key) or '').strip()
        clock = (request.POST.get(clock_key) or '').strip()
        return _parse_dt(f'{day}T{clock}') if day and clock else None
    return _parse_dt(request.POST.get(f'{prefix}{field}_time'))


def _resolve_leg(request, airline, prefix='', label='Departure',
                 exclude_flight_id=None, aircraft=None):
    """Parse and validate one leg of a schedule.

    ``prefix`` is empty for the departure leg and ``'return_'`` for the return
    leg, so both go through identical validation and the return leg cannot drift
    from the departure one.  An aircraft stays optional — a flight is a
    schedule, and the seat map is derived from the airline's fleet when no
    airframe is assigned yet — but an aircraft that *is* chosen must have a
    configured seat layout, or the leg would sell seats nobody can sit in.

    ``aircraft`` overrides whatever the POST selected, which is how a round trip
    reuses the departure airframe on its return leg while still validating it
    like a real choice.

    Returns ``(data, errors)`` where ``data`` holds Flight attributes.
    """
    label = label.rstrip()
    flight_number = (request.POST.get(prefix + 'flight_number') or '').strip().upper()
    origin_airport = Airport.objects.filter(
        pk=_post_pk(request, prefix + 'origin_airport') or 0,
        status=Airport.Status.ACTIVE).first()
    destination_airport = Airport.objects.filter(
        pk=_post_pk(request, prefix + 'destination_airport') or 0,
        status=Airport.Status.ACTIVE).first()
    departure = _posted_leg_datetime(request, prefix, 'departure')
    arrival = _posted_leg_datetime(request, prefix, 'arrival')
    if aircraft is None:
        aircraft = _posted_aircraft(request, prefix, airline)

    errors = []
    if not flight_number:
        errors.append(f"{label} flight number is required.")
    else:
        duplicates = Flight.objects.filter(flight_number=flight_number)
        if exclude_flight_id:
            duplicates = duplicates.exclude(pk=exclude_flight_id)
        if duplicates.exists():
            errors.append(f"Flight number '{flight_number}' already exists.")
    if origin_airport is None:
        errors.append(f"{label} origin airport is required.")
    if destination_airport is None:
        errors.append(f"{label} destination airport is required.")
    if origin_airport and destination_airport and origin_airport.pk == destination_airport.pk:
        errors.append("Origin and destination cannot be the same airport.")
    if not departure or not arrival:
        errors.append(f"{label} departure and arrival times are required.")
    elif arrival <= departure:
        errors.append(f"{label} arrival must be after departure.")
    if aircraft is not None:
        if aircraft.seat_layout_id is None:
            errors.append(
                f"{aircraft.tail_number} has no seat layout configured, so it "
                "cannot be sold. Configure its seat layout first.")
        elif departure and arrival and _aircraft_conflict(
                aircraft, departure, arrival, exclude_id=exclude_flight_id):
            errors.append(
                f"{aircraft.tail_number} is already scheduled during that time.")

    data = {
        'aircraft': aircraft,
        'flight_number': flight_number,
        'origin_airport': origin_airport,
        'destination_airport': destination_airport,
        'departure_time': departure,
        'arrival_time': arrival,
        'seat_type_prices': _posted_seat_type_prices(
            request, prefix, errors),
    }
    if origin_airport and destination_airport:
        origin = _airport_endpoint_payload(origin_airport)
        destination = _airport_endpoint_payload(destination_airport)
        data.update({
            'origin': origin['name'],
            'destination': destination['name'],
            'origin_code': origin['code'][:8],
            'destination_code': destination['code'][:8],
            'origin_country': origin['country'],
            'origin_province': origin['region'],
            'origin_municipality': origin['municipality'],
            'destination_country': destination['country'],
            'destination_province': destination['region'],
            'destination_municipality': destination['municipality'],
        })
    return data, errors


def _resolve_flight_schedule(request, flight=None, airline=None):
    """Parse and validate the whole Add/Update Flight form, both legs included.

    An aircraft is optional — a flight is only a schedule.  The sellable seats
    come from the seat layout of whichever aircraft operates the leg, falling
    back to the airline's default type (BR-042); an aircraft is only checked for
    availability when one is actually assigned (BR-041).

    A Round Trip is stored as two ``Flight`` rows that share a round-trip group,
    because the two legs can be operated by different aircraft and therefore
    have different cabins and seat maps.  The return leg's route is forced to
    mirror the outbound one rather than trusted from the form.

    Returns ``(result, errors)``.  ``result`` carries ``departure``/``return_leg``
    Flight attribute dicts plus the shared pricing and status fields.
    """
    # The URL pins the airline when the form was reached from an airline page;
    # otherwise the manager chooses it in the form itself.
    if airline is None:
        airline = Airline.objects.filter(
            pk=_post_pk(request, 'airline') or 0,
            status=Airline.Status.ACTIVE).first()

    trip_type = request.POST.get('trip_type') or (
        flight.trip_type if flight else Flight.TripType.ONE_WAY)
    if trip_type not in (Flight.TripType.ONE_WAY, Flight.TripType.ROUND_TRIP):
        trip_type = flight.trip_type if flight else Flight.TripType.ONE_WAY

    errors = []
    if airline is None:
        errors.append("Please choose an airline.")
    if airline is not None and not airline.fleet_entries.filter(is_active=True).exists():
        errors.append(
            f"{airline.name} has no aircraft types in its fleet, so there is no "
            "cabin to sell. Configure the fleet first.")

    exclude_id = flight.pk if flight else None
    departure, departure_errors = _resolve_leg(
        request, airline, prefix='', label='Departure', exclude_flight_id=exclude_id)
    errors.extend(departure_errors)

    # Only the departure leg's aircraft may still be "keep the current value"
    # when the key is absent, which happens on a partial update.
    if flight is not None and 'aircraft' not in request.POST:
        departure['aircraft'] = flight.aircraft

    return_leg = None
    if trip_type == Flight.TripType.ROUND_TRIP:
        # "Same aircraft as departure" posts a blank value, which is also how a
        # leg is left unassigned.  The two are told apart by NO_AIRCRAFT: blank
        # copies the departure airframe, and the sentinel keeps the return leg
        # open.  The inherited airframe is resolved before validation so it is
        # held to the same seat-layout and no-double-booking rules as a chosen
        # one instead of quietly skipping them.
        posted_return = (request.POST.get('return_aircraft') or '').strip()
        return_aircraft = None
        if posted_return == '' and departure.get('aircraft') is not None:
            return_aircraft = departure['aircraft']
        return_leg, return_errors = _resolve_leg(
            request, airline, prefix='return_', label='Return',
            exclude_flight_id=exclude_id, aircraft=return_aircraft)
        errors.extend(return_errors)
        # The return leg flies the route in reverse, so the form's copy of it is
        # cross-checked rather than believed: a mismatch means the manager
        # flipped one end of the journey by accident.
        if departure.get('origin_airport') and return_leg.get('origin_airport'):
            if return_leg['origin_airport'].pk != departure['destination_airport'].pk:
                errors.append(
                    "Return origin must be the departure destination "
                    f"({departure['destination']}).")
        if departure.get('destination_airport') and return_leg.get('destination_airport'):
            if return_leg['destination_airport'].pk != departure['origin_airport'].pk:
                errors.append(
                    "Return destination must be the departure origin "
                    f"({departure['origin']}).")
        if departure.get('departure_time') and return_leg.get('departure_time'):
            if return_leg['departure_time'].date() < departure['departure_time'].date():
                errors.append("Return date must not be earlier than the departure date.")
        # One airframe cannot fly both legs back to back.
        out_ac = departure.get('aircraft')
        back_ac = return_leg.get('aircraft')
        if out_ac is not None and back_ac is not None and out_ac.pk == back_ac.pk:
            if return_leg['departure_time'] and return_leg['arrival_time'] \
                    and _aircraft_conflict(
                        out_ac, return_leg['departure_time'],
                        return_leg['arrival_time'], exclude_id=exclude_id):
                errors.append(
                    f"{out_ac.tail_number} is already flying the return leg during "
                    "that time. Choose a different aircraft.")

    classification_legs = [departure]
    if return_leg is not None:
        classification_legs.append(return_leg)
    flight_classification = _validate_flight_classification(
        request, classification_legs, errors)

    result = {
        'airline': airline,
        'trip_type': trip_type,
        'flight_classification': flight_classification,
        'departure': departure,
        'return_leg': return_leg,
        'terminal': (request.POST.get('terminal') or '').strip()[:50],
        'gate': (request.POST.get('gate') or '').strip()[:50],
        'first_class_fare': request.POST.get('first_class_fare') or 0,
        'business_fare': request.POST.get('business_fare') or 0,
        'premium_economy_fare': request.POST.get('premium_economy_fare') or 0,
        'economy_fare': request.POST.get('economy_fare') or 0,
        'baggage_rate': (
            request.POST.get('baggage_rate')
            if request.POST.get('baggage_rate') not in (None, '')
            else flight.baggage_rate if flight is not None
            else DEFAULT_BAGGAGE_RATE
        ),
        'status': request.POST.get('status') or (flight.status if flight else Flight.Status.SCHEDULED),
    }
    return result, errors


# ---------------------------------------------------------------------------
# Connecting flights: one itinerary, several real legs
# ---------------------------------------------------------------------------
# The Add/Update Flight form posts its segments as ``seg_<n>_<field>`` with a
# ``segment_count``, so any number of connections can be added or removed in the
# browser without the server needing to know in advance how many there will be.
# Every field is still validated here: a post can lie about the segment count,
# the airports, the times or the aircraft, and each of those is re-checked here.


def _segment_key(index, field):
    return f"seg_{index}_{field}"


def _posted_segment_count(request):
    """How many legs the form says the journey has, capped at the sane maximum.

    The cap matters: a forged count of 100000 would otherwise make the
    validator loop over 100000 absent fields.
    """
    raw = (request.POST.get('segment_count') or '').strip()
    if not raw.isdigit():
        return 0
    return min(int(raw), MAX_ITINERARY_SEGMENTS + 1)


def _posted_time(request, index, field):
    return parse_clock(request.POST.get(_segment_key(index, field)))


def _posted_day(request, index, field):
    return _parse_date(request.POST.get(_segment_key(index, field)))


def _posted_decimal(request, key, default=0):
    """Read a money/weight field as a number, ignoring anything that is not one."""
    raw = (request.POST.get(key) or '').strip().replace(',', '')
    if not raw:
        return default
    try:
        value = Decimal(raw)
    except (InvalidOperation, TypeError, ValueError):
        return default
    return value if value >= 0 else default


def _posted_int(request, key, default=0):
    raw = (request.POST.get(key) or '').strip()
    return int(raw) if raw.isdigit() and int(raw) >= 0 else default


def _posted_airport(request, index, field):
    """The airport posted for one leg, only if it is a real active airport."""
    return Airport.objects.filter(
        pk=_post_pk(request, _segment_key(index, field)) or 0,
        status=Airport.Status.ACTIVE).first()


def _resolve_itinerary_leg(request, airline, index, label, exclude_flight_id=None):
    """Parse and validate one leg of a connecting journey.

    Times are read as *airport-local* date + clock and pinned to that airport's
    own timezone before anything is compared, so a Manila departure and a Dubai
    arrival are measured against real instants rather than two wall clocks.
    """
    errors = []
    flight_number = (request.POST.get(_segment_key(index, 'flight_number'))
                     or '').strip().upper()
    origin_airport = _posted_airport(request, index, 'origin_airport')
    destination_airport = _posted_airport(request, index, 'destination_airport')
    departure_day = _posted_day(request, index, 'departure_date')
    departure_clock = _posted_time(request, index, 'departure_time')
    arrival_day = _posted_day(request, index, 'arrival_date')
    arrival_clock = _posted_time(request, index, 'arrival_time')

    if not flight_number:
        errors.append(f"{label} flight number is required.")
    else:
        duplicates = Flight.objects.filter(flight_number=flight_number)
        if exclude_flight_id:
            duplicates = duplicates.exclude(pk=exclude_flight_id)
        if duplicates.exists():
            errors.append(f"Flight number '{flight_number}' already exists.")
    if origin_airport is None:
        errors.append(f"{label} departure airport is required.")
    if destination_airport is None:
        errors.append(f"{label} arrival airport is required.")
    if origin_airport and destination_airport and origin_airport.pk == destination_airport.pk:
        errors.append(
            f"{label}: departure and arrival airports cannot be the same "
            f"({origin_airport.code or origin_airport.airport_name}).")

    if not departure_day or not departure_clock:
        errors.append(f"{label} departure date and time are required.")
    if not arrival_day or not arrival_clock:
        errors.append(f"{label} arrival date and time are required.")

    departure_local = arrival_local = None
    if departure_day and departure_clock and origin_airport:
        departure_local = combine_local(departure_day, departure_clock,
                                        airport_timezone(origin_airport))
    if arrival_day and arrival_clock and destination_airport:
        arrival_local = combine_local(arrival_day, arrival_clock,
                                      airport_timezone(destination_airport))

    flight_minutes = None
    if departure_local and arrival_local:
        flight_minutes = segment_duration_minutes(
            departure_local, arrival_local,
            departure_local.tzinfo, arrival_local.tzinfo)
        if flight_minutes is None:
            errors.append(
                f"{label} arrival must be after departure "
                f"(the times are read in each airport's own time zone).")

    aircraft = _posted_aircraft(request, _segment_key(index, ''), airline)
    if aircraft is None:
        # A value was posted but did not survive the ownership check, so the
        # leg would quietly end up on the airline's default layout instead. That
        # is a forged or stale option, and the manager needs to be told rather
        # than left wondering why their airframe vanished.
        raw_aircraft = (request.POST.get(_segment_key(index, 'aircraft')) or '').strip()
        if raw_aircraft and raw_aircraft != NO_AIRCRAFT:
            errors.append(
                f"{label}: aircraft {raw_aircraft} is not an airframe of "
                f"{airline.name if airline else 'this airline'}. Pick one from "
                "the list, or leave it blank to use the airline's default fleet.")
    if aircraft is not None and aircraft.seat_layout_id is None:
        errors.append(
            f"{aircraft.tail_number} has no seat layout configured, so it "
            "cannot be sold. Configure its seat layout first.")

    data = {
        'flight_number': flight_number,
        'origin_airport': origin_airport,
        'destination_airport': destination_airport,
        'aircraft': aircraft,
        'departure_time': departure_local,
        'arrival_time': arrival_local,
        'segment_duration_minutes': flight_minutes or 0,
        'terminal': (request.POST.get(_segment_key(index, 'departure_terminal'))
                     or '').strip()[:50],
        'gate': (request.POST.get(_segment_key(index, 'departure_gate'))
                 or '').strip()[:50],
        'arrival_terminal': (request.POST.get(_segment_key(index, 'arrival_terminal'))
                             or '').strip()[:50],
        'arrival_gate': (request.POST.get(_segment_key(index, 'arrival_gate'))
                         or '').strip()[:50],
        'baggage_claim': (request.POST.get(_segment_key(index, 'baggage_claim'))
                          or '').strip()[:50],
        'check_in_time': _posted_time(request, index, 'check_in_time'),
        'boarding_time': _posted_time(request, index, 'boarding_time'),
        'checked_baggage_kg': _posted_int(
            request, _segment_key(index, 'checked_baggage_kg')),
        'cabin_baggage_kg': _posted_int(
            request, _segment_key(index, 'cabin_baggage_kg')),
        'departure_timezone': (origin_airport.timezone_name if origin_airport else ''),
        'arrival_timezone': (destination_airport.timezone_name
                             if destination_airport else ''),
        'first_class_fare': _posted_decimal(
            request, _segment_key(index, 'first_class_fare')),
        'business_fare': _posted_decimal(
            request, _segment_key(index, 'business_fare')),
        'premium_economy_fare': _posted_decimal(
            request, _segment_key(index, 'premium_economy_fare')),
        'economy_fare': _posted_decimal(
            request, _segment_key(index, 'economy_fare')),
        'seat_type_prices': _posted_seat_type_prices(
            request, _segment_key(index, ''), errors),
    }
    if origin_airport and destination_airport:
        origin = _airport_endpoint_payload(origin_airport)
        destination = _airport_endpoint_payload(destination_airport)
        data.update({
            'origin': origin['name'],
            'destination': destination['name'],
            'origin_code': origin['code'][:8],
            'destination_code': destination['code'][:8],
            'origin_country': origin['country'],
            'origin_province': origin['region'],
            'origin_municipality': origin['municipality'],
            'destination_country': destination['country'],
            'destination_province': destination['region'],
            'destination_municipality': destination['municipality'],
        })

    # A single airframe cannot be in two places at once, checked across the
    # whole journey rather than leg by leg (see _check_itinerary_aircraft).
    return data, errors


def _check_itinerary_sequence(legs, errors, min_connection_minutes=0,
                              max_connection_minutes=0):
    """The rules that make a chain of legs one flyable journey.

    Three things must hold between consecutive legs:

    1. the previous leg's arrival airport *is* the next leg's departure airport,
    2. the next leg departs after the previous one arrives, and
    3. the connection is long enough to make (and not longer than the operator
       allows).

    A mismatch on (1) is the interesting one: MNL->SIN followed by CEB->DXB is
    two flights, not one journey, and a passenger holding both would be stranded
    in Singapore.
    """
    from zoneinfo import ZoneInfo

    for index, (previous, current) in enumerate(zip(legs, legs[1:]), start=2):
        prev_arrival = previous.get('destination_airport')
        next_origin = current.get('origin_airport')
        if prev_arrival and next_origin and prev_arrival.pk != next_origin.pk:
            errors.append(
                f"Segment {index} departs from "
                f"{next_origin.code or next_origin.airport_name} but segment "
                f"{index - 1} arrives at "
                f"{prev_arrival.code or prev_arrival.airport_name}. Each "
                "connection must continue from the airport the previous leg "
                "arrived at.")
        prev_arrival_at = previous.get('arrival_time')
        next_departure_at = current.get('departure_time')
        if prev_arrival_at and next_departure_at:
            minutes = layover_minutes(
                prev_arrival_at, next_departure_at,
                ZoneInfo(previous.get('arrival_timezone') or DEFAULT_AIRPORT_TIMEZONE),
                ZoneInfo(current.get('departure_timezone') or DEFAULT_AIRPORT_TIMEZONE))
            if minutes is None:
                errors.append(
                    f"Segment {index} departs before segment {index - 1} "
                    "arrives. A connection has to happen after the passenger "
                    "has landed.")
            elif min_connection_minutes and minutes < min_connection_minutes:
                errors.append(
                    f"Segment {index} connects after only {format_duration(minutes)}; "
                    f"this itinerary needs at least "
                    f"{format_duration(min_connection_minutes)} to make the "
                    "connection.")
            elif max_connection_minutes and minutes > max_connection_minutes:
                errors.append(
                    f"Segment {index} connects after {format_duration(minutes)}, "
                    f"longer than the {format_duration(max_connection_minutes)} "
                    "this itinerary allows.")


def _check_itinerary_aircraft(legs, errors, exclude_ids=()):
    """One airframe cannot fly two legs of the same journey at the same time."""
    for index, leg in enumerate(legs, start=1):
        aircraft = leg.get('aircraft')
        if aircraft is None:
            continue
        departure, arrival = leg.get('departure_time'), leg.get('arrival_time')
        if not (departure and arrival):
            continue
        if _aircraft_conflict(aircraft, departure, arrival,
                              exclude_id=exclude_ids[index - 1] if exclude_ids else None):
            errors.append(
                f"Segment {index}: {aircraft.tail_number} is already scheduled "
                "during that time.")
        for other_index, other in enumerate(legs, start=1):
            if other_index <= index or other.get('aircraft') is not aircraft:
                continue
            other_departure = other.get('departure_time')
            other_arrival = other.get('arrival_time')
            if not (other_departure and other_arrival):
                continue
            if departure < other_arrival and other_departure < arrival:
                errors.append(
                    f"Segments {index} and {other_index} both use "
                    f"{aircraft.tail_number} at the same time. One aircraft "
                    "cannot fly two legs at once.")


def _check_itinerary_flight_numbers(legs, errors):
    """No two legs of one journey may share a flight number.

    The per-leg check only looks at what is already in the database, so a number
    that appears twice in a *new* journey would otherwise sail through and be
    written to two rows.  Two segments of one ticket under the same number cannot
    be told apart at the gate or on a boarding pass.
    """
    seen = {}
    for index, leg in enumerate(legs, start=1):
        number = (leg.get('flight_number') or '').strip()
        if not number:
            continue
        if number in seen:
            errors.append(
                f"Segments {seen[number]} and {index} both use flight number "
                f"'{number}'. Every leg of a journey needs its own number.")
        else:
            seen[number] = index


def _resolve_itinerary_schedule(request, airline=None, itinerary=None):
    """Parse and validate a whole connecting itinerary, server-side.

    Returns ``(result, errors)``.  ``result['legs']`` is a list of ``Flight``
    attribute dicts in travel order, ready to be turned into rows.  The same
    function serves create and update, so a journey cannot be created with rules
    it could not be edited under.
    """
    if airline is None:
        airline = Airline.objects.filter(
            pk=_post_pk(request, 'airline') or 0,
            status=Airline.Status.ACTIVE).first()
    if itinerary is not None:
        airline = airline or itinerary.airline

    trip_type = request.POST.get('trip_type') or (
        itinerary.trip_type if itinerary else Flight.TripType.ONE_WAY)
    if trip_type not in (Flight.TripType.ONE_WAY, Flight.TripType.ROUND_TRIP):
        trip_type = itinerary.trip_type if itinerary else Flight.TripType.ONE_WAY

    errors = []
    if airline is None:
        errors.append("Please choose an airline.")
    if airline is not None and not airline.fleet_entries.filter(is_active=True).exists():
        errors.append(
            f"{airline.name} has no aircraft types in its fleet, so there is no "
            "cabin to sell. Configure the fleet first.")

    # Existing legs, so an update can exclude each leg's own row from the
    # duplicate and double-booking checks instead of colliding with itself.
    existing = list(itinerary.ordered_legs) if itinerary is not None else []
    exclude_ids = [None] * MAX_ITINERARY_SEGMENTS
    for index in range(min(len(existing), MAX_ITINERARY_SEGMENTS)):
        posted_id = _post_pk(request, _segment_key(index, 'id'))
        if posted_id and any(leg.pk == posted_id for leg in existing):
            exclude_ids[index] = posted_id

    count = _posted_segment_count(request)
    if count < 1:
        errors.append("A connecting itinerary needs at least one flight segment.")
    elif count > MAX_ITINERARY_SEGMENTS:
        errors.append(
            f"A journey can have at most {MAX_ITINERARY_SEGMENTS} segments.")
    if count == 1:
        errors.append(
            "A connecting itinerary needs at least 2 flight segments. Use "
            "Direct for a single flight.")

    legs = []
    for index in range(min(count, MAX_ITINERARY_SEGMENTS)):
        leg, leg_errors = _resolve_itinerary_leg(
            request, airline, index, f"Segment {index + 1}",
            exclude_flight_id=exclude_ids[index])
        leg['segment_order'] = index + 1
        leg['id'] = exclude_ids[index]
        legs.append(leg)
        errors.extend(leg_errors)

    min_connection = _posted_int(request, 'min_connection_minutes', 45)
    max_connection = _posted_int(request, 'max_connection_minutes', 0)
    if max_connection and min_connection > max_connection:
        errors.append(
            "The minimum connection time cannot be longer than the maximum "
            "connection time.")

    # Sequence and aircraft checks only make sense on legs that parsed, so they
    # run on what came back and report whatever is missing rather than crashing.
    _check_itinerary_sequence(legs, errors, min_connection, max_connection)
    _check_itinerary_aircraft(legs, errors, exclude_ids)
    _check_itinerary_flight_numbers(legs, errors)
    flight_classification = _validate_flight_classification(request, legs, errors)

    result = {
        'airline': airline,
        'trip_type': trip_type,
        'flight_classification': flight_classification,
        'legs': legs,
        'status': (request.POST.get('itinerary_status')
                   or (itinerary.status if itinerary else Flight.Status.SCHEDULED)),
        'operating_days': (request.POST.get('operating_days') or '').strip()[:40],
        'booking_available': request.POST.get('booking_available') is not None,
        'base_fare': _posted_decimal(request, 'base_fare'),
        'taxes': _posted_decimal(request, 'taxes'),
        'airport_fees': _posted_decimal(request, 'airport_fees'),
        'fuel_surcharge': _posted_decimal(request, 'fuel_surcharge'),
        'service_fee': _posted_decimal(request, 'service_fee'),
        'discount': _posted_decimal(request, 'discount'),
        'baggage_rate': (
            _posted_decimal(request, 'itinerary_baggage_rate')
            if request.POST.get('itinerary_baggage_rate') not in (None, '')
            else itinerary.baggage_rate if itinerary is not None
            else DEFAULT_BAGGAGE_RATE
        ),
        'is_refundable': request.POST.get('is_refundable') is not None,
        'is_changeable': request.POST.get('is_changeable') is not None,
        'change_fee': _posted_decimal(request, 'change_fee'),
        'cancellation_fee': _posted_decimal(request, 'cancellation_fee'),
        'min_advance_booking_hours': _posted_int(request, 'min_advance_booking_hours'),
        'min_connection_minutes': min_connection,
        'max_connection_minutes': max_connection,
    }
    if not result['base_fare'] and legs:
        # A journey with no base fare would be sold at zero, which is a booking
        # the platform cannot take money for.
        result['base_fare'] = sum(
            (leg.get('economy_fare') or 0) for leg in legs)
    return result, errors


def _save_itinerary(result, itinerary=None):
    """Write a validated itinerary and its legs to the database.

    The legs are saved in travel order inside the caller's transaction so a
    failure part-way cannot leave a journey whose segment 2 has no segment 1.
    """
    airline = result['airline']
    if itinerary is None:
        itinerary = FlightItinerary(airline=airline)
    for key in ('trip_type', 'status', 'operating_days', 'booking_available',
                'base_fare', 'taxes', 'airport_fees', 'fuel_surcharge',
                'service_fee', 'discount', 'baggage_rate', 'is_refundable',
                'is_changeable', 'change_fee', 'cancellation_fee',
                'min_advance_booking_hours', 'min_connection_minutes',
                'max_connection_minutes'):
        setattr(itinerary, key, result[key])
    itinerary.route_scope = (result['flight_classification']
                             or itinerary.route_scope)
    itinerary.save()

    existing = {leg.pk: leg for leg in itinerary.ordered_legs}
    seen = set()
    saved = []
    for leg in result['legs']:
        leg_id = leg.get('id')
        flight = existing.get(leg_id) if leg_id else None
        if flight is None:
            flight = Flight(airline=airline, itinerary=itinerary)
        for key, value in leg.items():
            if key in ('id',):
                continue
            setattr(flight, key, value)
        flight.airline = airline
        flight.itinerary = itinerary
        flight.trip_type = Flight.TripType.ONE_WAY
        flight.trip_role = TripRole.OUTBOUND
        flight.round_trip_group = None
        flight.paired_flight = None
        flight.flight_classification = result['flight_classification']
        flight.save()
        seen.add(flight.pk)
        saved.append(flight)
        _apply_aircraft_status(flight, None)

    # A leg the manager deleted is removed with the journey: leaving it would
    # strand the sequence (a segment 2 with no segment 1) and it would still
    # appear in search as a separate direct flight.
    for pk, flight in existing.items():
        if pk not in seen:
            flight.delete()
    itinerary.refresh_timing()
    itinerary.save()
    return itinerary, saved


def _leg_text(leg, rejected, field):
    """Read a short text field off a segment, whether it is a row or a dict."""
    return (leg.get(field) or '') if rejected else (getattr(leg, field, '') or '')


def _leg_number(leg, rejected, field):
    """Read a numeric field off a segment, whether it is a row or a dict."""
    return (leg.get(field) or 0) if rejected else (getattr(leg, field, 0) or 0)


def _leg_clock(leg, rejected, field):
    """A HH:MM string for a time field, which may be stored as a time or a dt."""
    value = leg.get(field) if rejected else getattr(leg, field, None)
    if not value:
        return ''
    try:
        return value.strftime('%H:%M')
    except AttributeError:
        return str(value)[:5]


def _itinerary_form_context(airline=None, itinerary=None, legs=None):
    """Context for the connecting-flight part of the flight form.

    The aircraft list stays the airline's own, exactly as on the direct form, so
    an Emirates airframe can never be offered on a Cebu Pacific journey.  When a
    rejected POST comes back, ``legs`` carries what was actually typed so the
    manager does not lose the whole journey to one bad field.
    """
    if itinerary is not None:
        airline = itinerary.airline
    legs = itinerary.ordered_legs if itinerary is not None else (legs or [])
    # The segment inputs are split into a date and a clock so each is read in its
    # own airport's time zone, so the form needs the legs as *local* wall clock
    # strings rather than the UTC values stored in the columns.
    #
    # Two shapes arrive here. A saved itinerary (and a plain GET) hands over
    # ``Flight`` rows, whose times are UTC in the database and need the segment's
    # own zone. A rejected POST hands over the attribute dicts straight out of
    # :func:`_resolve_itinerary_leg`, whose times are already the local values
    # the manager typed, so they are used as they are.
    rejected = bool(legs) and isinstance(legs[0], dict)
    timing = {'legs': []} if rejected else itinerary_timing(legs)
    by_pk = {leg.pk: entry for leg, entry in zip(legs, timing['legs'])}
    seat_types = list(SeatType.objects.all().order_by('name'))
    leg_fields = []
    for position, leg in enumerate(legs):
        entry = by_pk.get(getattr(leg, 'pk', None), {})
        if rejected:
            departure = leg.get('departure_time')
            arrival = leg.get('arrival_time')
            origin, destination = leg.get('origin_airport'), leg.get('destination_airport')
            aircraft_id, leg_id = '', leg.get('id') or ''
        else:
            departure = entry.get('departure_local')
            arrival = entry.get('arrival_local')
            origin = leg.origin_airport if leg.origin_airport_id else None
            destination = leg.destination_airport if leg.destination_airport_id else None
            aircraft_id, leg_id = leg.aircraft_id or '', leg.pk
        fields = {
            'id': leg_id,
            'flight_number': leg['flight_number'] if rejected else (leg.flight_number or ''),
            'aircraft': aircraft_id,
            'origin': origin.pk if origin else '',
            'origin_code': origin.code or '' if origin else '',
            'origin_city': origin.city or '' if origin else '',
            'destination': destination.pk if destination else '',
            'destination_code': destination.code or '' if destination else '',
            'destination_city': destination.city or '' if destination else '',
            'departure_date': departure.strftime('%Y-%m-%d') if departure else '',
            'departure_time': departure.strftime('%H:%M') if departure else '',
            'arrival_date': arrival.strftime('%Y-%m-%d') if arrival else '',
            'arrival_time': arrival.strftime('%H:%M') if arrival else '',
            'departure_terminal': _leg_text(leg, rejected, 'terminal'),
            'departure_gate': _leg_text(leg, rejected, 'gate'),
            'arrival_terminal': _leg_text(leg, rejected, 'arrival_terminal'),
            'arrival_gate': _leg_text(leg, rejected, 'arrival_gate'),
            'baggage_claim': _leg_text(leg, rejected, 'baggage_claim'),
            'check_in_time': _leg_clock(leg, rejected, 'check_in_time'),
            'boarding_time': _leg_clock(leg, rejected, 'boarding_time'),
            'checked_baggage_kg': _leg_number(leg, rejected, 'checked_baggage_kg'),
            'cabin_baggage_kg': _leg_number(leg, rejected, 'cabin_baggage_kg'),
            'economy_fare': str(_leg_number(leg, rejected, 'economy_fare')),
            'premium_economy_fare': str(_leg_number(leg, rejected, 'premium_economy_fare')),
            'business_fare': str(_leg_number(leg, rejected, 'business_fare')),
            'first_class_fare': str(_leg_number(leg, rejected, 'first_class_fare')),
        }
        saved_prices = (leg.get('seat_type_prices', {}) if rejected
                        else getattr(leg, 'seat_type_prices', {})) or {}
        for seat_type in seat_types:
            fields[f'seat_type_price_{seat_type.code}'] = saved_prices.get(
                seat_type.code, '')
        leg_fields.append(fields)
    active_airlines = _active_airlines_unique_names()
    return {
        'airline': airline,
        'airlines': active_airlines,
        'airlines_json': json.dumps([
            {'id': a.pk, 'name': a.name, 'logo': a.logo_url,
             'types': [{'id': t.pk, 'label': t.label,
                        'seats': t.typical_capacity}
                       for t in _fleet_types(a)],
             'aircrafts': [
                 {'id': ac.pk, 'label': f"{ac.model_name} ({ac.tail_number})",
                  'type': ac.aircraft_type_id,
                  'map': ac.seat_layout.seat_map,
                  'seats': ac.seat_layout.total_capacity}
                 for ac in a.aircrafts.filter(status=Aircraft.Status.AVAILABLE)
                 .select_related('aircraft_type__manufacturer', 'seat_layout')]}
            for a in active_airlines]),
        'itinerary': itinerary,
        'itinerary_legs': legs,
        # A plain list, not a pre-dumped string: the template hands it to
        # json_script, which serialises it itself. Everything in it is already a
        # str/int/bool so the amounts stay exact.
        'itinerary_legs_data': leg_fields,
        'flight_type': (itinerary.flight_type if itinerary is not None
                        else FlightItinerary.FlightType.CONNECTING),
        'max_segments': MAX_ITINERARY_SEGMENTS,
        'default_baggage_rate': DEFAULT_BAGGAGE_RATE,
        'timezones': sorted({
            tz for tz in Airport.objects.exclude(timezone='')
            .values_list('timezone', flat=True).distinct() if tz}),
    }



@manager_required
def flight_detail(request, flight_id):
    flight = get_object_by_slug_or_404(
        Flight.objects.select_related(
            'airline', 'aircraft__aircraft_type__manufacturer',
            'aircraft__seat_layout__aircraft_type__manufacturer',
            'airline__default_aircraft_type__manufacturer',
            'origin_airport', 'destination_airport',
        ).prefetch_related('bookings'),
        flight_id)
    # A leg of a connecting journey is one row of a bigger journey, so opening
    # it lands on the itinerary. The manager then edits or views the whole
    # thing, never one leg out of context.
    if flight.itinerary_id:
        active_assignment = getattr(
            request, 'active_simulation_assignment', None)
        is_airline_manager_assignment = (
            active_assignment is not None
            and active_assignment.role == 'AIRLINE_MANAGER'
        )
        if (not is_airline_manager_assignment
                and (not can_access_module(request.user, 'airlines')
                     or active_assignment is not None)):
            return redirect('airlines:itinerary_public_detail', flight.itinerary.pk)
        return redirect('airlines:itinerary_detail', flight.itinerary.pk)
    remaining = flight.capacity - _booked_seats(flight)
    active_assignment = getattr(request, 'active_simulation_assignment', None)
    is_airline_manager_assignment = (
        active_assignment is not None
        and active_assignment.role == 'AIRLINE_MANAGER'
    )
    can_manage_airline = (
        (can_access_module(request.user, 'airlines')
         and active_assignment is None)
        or is_airline_manager_assignment
    )
    if can_manage_airline:
        timing = itinerary_timing([flight])
        route_points = [
            {
                'code': (
                    flight.origin_airport.code if flight.origin_airport_id
                    else flight.origin_code or flight.origin
                ),
                'city': (
                    flight.origin_airport.city if flight.origin_airport_id
                    else flight.origin_municipality or flight.origin
                ),
            },
            {
                'code': (
                    flight.destination_airport.code
                    if flight.destination_airport_id
                    else flight.destination_code or flight.destination
                ),
                'city': (
                    flight.destination_airport.city
                    if flight.destination_airport_id
                    else flight.destination_municipality or flight.destination
                ),
            },
        ]
        schedule_active = flight.status in (
            Flight.Status.SCHEDULED, Flight.Status.DELAYED
        )
        return render(request, 'airlines/itinerary_detail.html', {
            'flight': flight,
            'timing': timing,
            'first_leg': flight,
            'last_leg': flight,
            'remaining': remaining,
            'seat_pricing_by_segment': [{
                'label': flight.flight_number or flight.leg_label,
                'seat_types': _flight_seat_type_prices(
                    flight, _seat_map(flight), '₱'),
            }],
            'route_points': route_points,
            'schedule_route_label': flight.leg_label,
            'schedule_airline': flight.airline,
            'schedule_stops': 0,
            'schedule_segment_count': 1,
            'schedule_duration_label': timing['total_label'],
            'schedule_active': schedule_active,
            'schedule_status_label': (
                'Active' if schedule_active else flight.get_status_display()
            ),
            'aircraft_label': (
                flight.aircraft.model_name if flight.aircraft_id
                else 'Not assigned'
            ),
            'schedule_edit_url': reverse(
                'airlines:update_flight', args=[flight.id]
            ),
        })
    seat_pricing = _flight_seat_type_prices(flight, _seat_map(flight), '₱')
    return render(request, 'airlines/flight_detail.html', {
        'flight': flight,
        'remaining': remaining,
        'seat_layout': flight.seat_layout,
        'seat_pricing': seat_pricing,
        'seat_pricing_note': _seat_types_note(seat_pricing),
        'can_book_flight': (
            active_assignment is not None
            and active_assignment.role == 'PASSENGER_AIRLINE'
            and remaining > 0
            and resource_is_bookable(flight)
            and flight.status in (Flight.Status.SCHEDULED, Flight.Status.DELAYED)
        ),
        'can_manage_airline': can_manage_airline,
    })


def _itinerary_seat_maps(itinerary):
    """Per-leg seat availability and seat map for a connecting journey.

    Each leg is a different airframe, so each gets its own map: 12A on the MNL-SIN
    aircraft says nothing about the SIN-DXB one.  A leg with no seat layout
    configured is reported as unavailable rather than silently drawing an empty
    cabin nobody can book.
    """
    rows = []
    for leg in itinerary.ordered_legs:
        seat_map = _seat_map(leg)
        capacity = leg.capacity
        rows.append({
            'flight': leg,
            'seat_map': seat_map,
            'remaining': max(0, capacity - _booked_seats(leg)),
            'cabin_classes': leg.cabin_classes,
        })
    return rows


@manager_required
def itinerary_detail(request, itinerary_id):
    """The whole connecting journey: every leg, every layover, the whole price.

    The manager screen, so it also carries the edit and delete-deactivate
    controls for the schedule.
    """
    itinerary = get_object_or_404(
        FlightItinerary.objects.select_related('airline').prefetch_related(
            'legs__origin_airport',
            'legs__destination_airport',
            'legs__aircraft__aircraft_type__manufacturer',
        ),
        pk=itinerary_id,
    )
    legs = itinerary.ordered_legs
    timing = itinerary_timing(legs)
    segment_rows = _itinerary_seat_maps(itinerary)
    seat_pricing_by_segment = [{
        'label': row['flight'].flight_number or row['flight'].leg_label,
        'seat_types': _flight_seat_type_prices(
            row['flight'], row['seat_map'], '₱'),
    } for row in segment_rows]
    route_points = []
    if legs:
        route_points.append({
            'code': legs[0].origin_airport.code,
            'city': legs[0].origin_airport.city,
        })
        route_points.extend({
            'code': leg.destination_airport.code,
            'city': leg.destination_airport.city,
        } for leg in legs)
    itinerary_active = (
        itinerary.status == FlightItinerary.Status.SCHEDULED
        and itinerary.booking_available
    )
    aircraft_labels = {
        leg.aircraft.model_name for leg in legs if leg.aircraft_id
    }
    aircraft_label = (
        next(iter(aircraft_labels)) if len(aircraft_labels) == 1
        else 'Multiple aircraft' if aircraft_labels
        else 'Not assigned'
    )
    if itinerary_active:
        itinerary_status_label = 'Active'
    elif (itinerary.status == FlightItinerary.Status.SCHEDULED
          and not itinerary.booking_available):
        itinerary_status_label = 'Inactive'
    else:
        itinerary_status_label = itinerary.get_status_display()
    return render(request, 'airlines/itinerary_detail.html', {
        'itinerary': itinerary,
        'timing': timing,
        'legs': legs,
        'route_points': route_points,
        'first_leg': legs[0] if legs else None,
        'last_leg': legs[-1] if legs else None,
        'remaining': min([row['remaining'] for row in segment_rows] or [0]),
        'segment_maps': segment_rows,
        'seat_pricing_by_segment': seat_pricing_by_segment,
        'itinerary_active': itinerary_active,
        'itinerary_status_label': itinerary_status_label,
        'aircraft_label': aircraft_label,
        'schedule_route_label': itinerary.route_label,
        'schedule_airline': itinerary.airline,
        'schedule_stops': itinerary.stops,
        'schedule_segment_count': itinerary.segment_count,
        'schedule_duration_label': timing['total_label'],
        'schedule_active': itinerary_active,
        'schedule_status_label': itinerary_status_label,
        'schedule_edit_url': reverse(
            'airlines:update_itinerary', args=[itinerary.id]
        ),
    })


@login_required
def itinerary_public_detail(request, itinerary_id):
    """The passenger-facing timeline for one connecting journey.

    Shows only this itinerary — never another flight, and never land
    transportation — with a segment per real leg and the layover between them.
    """
    itinerary = get_object_or_404(
        FlightItinerary.objects.select_related('airline'),
        pk=itinerary_id)
    if not itinerary.is_bookable():
        messages.warning(request, "This journey is not currently bookable.")
        return redirect('airlines:list')
    timing = itinerary.timing
    segment_rows = _itinerary_seat_maps(itinerary)
    seat_pricing_by_segment = [{
        'label': row['flight'].flight_number or row['flight'].leg_label,
        'seat_types': _flight_seat_type_prices(
            row['flight'], row['seat_map'], '₱'),
    } for row in segment_rows]
    return render(request, 'airlines/itinerary_public.html', {
        'itinerary': itinerary,
        'timing': timing,
        'legs': itinerary.ordered_legs,
        'segment_rows': segment_rows,
        'seat_pricing_by_segment': seat_pricing_by_segment,
        'remaining': min([row['remaining'] for row in segment_rows] or [0]),
        'trip_type': itinerary.trip_type,
    })


def _shared_leg_fields(data):
    """The pricing/status fields both legs of a trip are sold on."""
    return {key: data[key] for key in (
        'flight_classification', 'terminal', 'gate', 'first_class_fare',
        'business_fare', 'premium_economy_fare', 'economy_fare',
        'baggage_rate', 'status')}


def _save_round_trip(request, flight, result):
    """Persist a Round Trip as two linked flight rows.

    The two legs are separate ``Flight`` rows rather than one row with a return
    date, because the airline can operate the return with a different aircraft —
    and then it has a different cabin, capacity and seat map.  Both rows share a
    ``round_trip_group`` and point at each other, so either leg can be opened and
    still find its partner.
    """
    group = uuid.uuid4()
    shared = _shared_leg_fields(result)
    departure = result['departure']
    flight.airline = result['airline']
    flight.trip_type = Flight.TripType.ROUND_TRIP
    flight.trip_role = TripRole.OUTBOUND
    flight.round_trip_group = group
    for key, value in departure.items():
        setattr(flight, key, value)
    for key, value in shared.items():
        setattr(flight, key, value)
    flight.save()

    leg = result['return_leg']
    back = Flight(
        airline=result['airline'],
        trip_type=Flight.TripType.ONE_WAY,
        trip_role=TripRole.RETURN,
        round_trip_group=group,
        paired_flight=flight,
        **leg, **shared,
    )
    back.full_clean(exclude=['paired_flight'], validate_unique=False)
    back.save()
    flight.paired_flight = back
    flight.save(update_fields=['paired_flight'])
    return back


def _apply_aircraft_status(flight, previous_aircraft_id):
    """Keep the ASSIGNED/AVAILABLE flag in step with the flights that use it.

    An airframe is only released back to AVAILABLE when no other scheduled or
    delayed flight is still pointing at it, otherwise reassigning a leg would
    free an aircraft that is still in the air.
    """
    if previous_aircraft_id and previous_aircraft_id != flight.aircraft_id:
        old = Aircraft.objects.filter(pk=previous_aircraft_id).first()
        if old is not None and not old.flights.exclude(
                pk=flight.pk).filter(
                status__in=(Flight.Status.SCHEDULED, Flight.Status.DELAYED)).exists():
            old.status = Aircraft.Status.AVAILABLE
            old.save(update_fields=['status'])
    if flight.aircraft_id:
        flight.aircraft.status = (
            Aircraft.Status.ASSIGNED
            if flight.status in (Flight.Status.SCHEDULED, Flight.Status.DELAYED)
            else Aircraft.Status.AVAILABLE)
        flight.aircraft.save(update_fields=['status'])


def _is_connecting_post(request):
    """Whether a submitted flight form is asking for a connecting itinerary.

    Read from the form rather than inferred, so the manager's choice of
    Direct / Connecting is the thing that decides which branch runs.
    """
    value = (request.POST.get('flight_type') or '').strip().upper()
    return value == FlightItinerary.FlightType.CONNECTING


def _add_itinerary(request, airline, airline_fixed=False):
    """Create a connecting itinerary from the Add Flight form.

    Everything is validated by :func:`_resolve_itinerary_schedule` before a row
    is written, and the whole save runs in one transaction so a rejected leg
    cannot leave half a journey behind.
    """
    posted_legs = None
    posted_classification = normalize_route_scope(
        _query_str(request, 'flight_classification'))
    if request.method == 'POST':
        result, errors = _resolve_itinerary_schedule(request, airline=airline)
        if errors:
            for error in errors:
                messages.error(request, error)
            posted_legs = result['legs']
            posted_classification = result['flight_classification']
            airline = result['airline'] or airline
        else:
            with transaction.atomic():
                itinerary, legs = _save_itinerary(result)
            route = itinerary.route_label
            log_activity(request.user, "Added flight itinerary",
                         f"{itinerary.itinerary_reference} - {route} "
                         f"({itinerary.segment_count} segments, "
                         f"{itinerary.stops} stop"
                         f"{'s' if itinerary.stops != 1 else ''})")
            messages.success(
                request,
                f"Itinerary {itinerary.itinerary_reference} added: {route} "
                f"— {itinerary.stops_label}, {itinerary.total_duration_label} "
                f"total.")
            return redirect('airlines:itinerary_detail', itinerary.pk)

    context = _flight_form_context(
        airline=airline, airline_fixed=airline_fixed,
        flight_classification=posted_classification,
        posted_data=request.POST if request.method == 'POST' else None)
    context.update(_itinerary_form_context(airline=airline, legs=posted_legs))
    context['flight_type'] = FlightItinerary.FlightType.CONNECTING
    return render(request, 'airlines/flight_form.html', context)


def _update_itinerary(request, itinerary):
    """Edit a connecting journey, adding, reordering or removing legs.

    Each leg's row id travels with the form, so editing a journey reuses its
    existing ``Flight`` rows rather than deleting and recreating them: a booked
    leg keeps its seat bookings.  Legs whose ids the manager removed are deleted
    by :func:`_save_itinerary`.
    """
    posted_classification = itinerary.route_scope
    if request.method == 'POST':
        result, errors = _resolve_itinerary_schedule(
            request, airline=itinerary.airline, itinerary=itinerary)
        if errors:
            for error in errors:
                messages.error(request, error)
            posted_classification = result['flight_classification']
            context = _flight_form_context(
                airline=itinerary.airline, airline_fixed=True,
                flight_classification=posted_classification)
            context.update(_itinerary_form_context(
                airline=itinerary.airline, itinerary=itinerary,
                legs=result['legs']))
            context['flight_type'] = FlightItinerary.FlightType.CONNECTING
            context['itinerary'] = itinerary
            return render(request, 'airlines/flight_form.html', context)
        with transaction.atomic():
            itinerary, legs = _save_itinerary(result, itinerary=itinerary)
        log_activity(request.user, "Updated flight itinerary",
                     f"{itinerary.itinerary_reference} - {itinerary.route_label} "
                     f"({itinerary.segment_count} segments)")
        messages.success(
            request,
            f"Itinerary {itinerary.itinerary_reference} updated: "
            f"{itinerary.route_label} — {itinerary.stops_label}.")
        return redirect('airlines:itinerary_detail', itinerary.pk)

    context = _flight_form_context(
        airline=itinerary.airline, airline_fixed=True,
        flight_classification=posted_classification)
    context.update(_itinerary_form_context(airline=itinerary.airline,
                                          itinerary=itinerary))
    context['flight_type'] = FlightItinerary.FlightType.CONNECTING
    return render(request, 'airlines/flight_form.html', context)


@manager_required
def update_itinerary(request, itinerary_id):
    """Edit a whole connecting itinerary, reachable from any of its legs."""
    itinerary = get_object_or_404(
        FlightItinerary.objects.select_related('airline'), pk=itinerary_id)
    return _update_itinerary(request, itinerary)


@manager_required
def add_flight(request, airline_id=None):
    """Create a flight schedule entry.

    ``airline_id`` is optional: without it the manager picks the airline in the
    form, so a schedule can be created without navigating through airline and
    aircraft records first.  Either way the aircraft list is that airline's own
    fleet, and the seat map follows from whatever aircraft is chosen.

    A Round Trip saves the outbound leg plus its return leg as two linked
    flights, so each segment can be flown — and sold — with its own aircraft.

    A Connecting flight saves one itinerary plus a ``Flight`` row per leg, so the
    journey is searched, shown and ticketed as a single thing while each leg
    keeps its own aircraft, cabin, seat map and fare.
    """
    if not can_create_flight(request.user):
        raise PermissionDenied('You are not authorised to add flights.')
    airline = get_object_or_404(Airline, pk=airline_id) if airline_id is not None else None
    assigned_airline_ids = _assigned_airline_ids_for_management(request)
    if airline is not None and assigned_airline_ids is not None and airline.pk not in assigned_airline_ids:
        raise PermissionDenied('You are not assigned to this airline.')
    airline_fixed = airline_id is not None
    if airline is None and request.method == 'GET':
        # The aircraft list is airline-scoped, so the standalone form pre-selects
        # the airline from the query string and narrows the fleet to match.
        selected = _query_pk(request, 'airline')
        airline = Airline.objects.filter(
            pk=selected, status=Airline.Status.ACTIVE).first() if selected else None

    # A connecting journey is a different form, so it is branched on up front and
    # gets its own view rather than being threaded through the direct one.
    if _is_connecting_post(request) or _query_str(request, 'flight_type') == 'CONNECTING':
        return _add_itinerary(request, airline, airline_fixed)

    aircraft_type = _query_pk(request, 'aircraft_type')
    return_aircraft_type = _query_pk(request, 'return_aircraft_type')
    trip_type = _query_str(request, 'trip_type') or Flight.TripType.ONE_WAY
    # A rejected POST re-renders with what the manager actually chose, so the
    # return section stays open and the typed values are not silently lost.
    posted_trip_type = None
    posted_classification = normalize_route_scope(
        _query_str(request, 'flight_classification'))
    if request.method == 'POST':
        result, errors = _resolve_flight_schedule(request, airline=airline)
        if errors:
            for error in errors:
                messages.error(request, error)
            posted_trip_type = result['trip_type']
            posted_classification = result['flight_classification']
            airline = result['airline'] or airline
            departure = result['departure']
            aircraft_type = (departure['aircraft'].aircraft_type_id
                             if departure.get('aircraft') else aircraft_type)
            return_leg = result.get('return_leg') or {}
            return_aircraft_type = (return_leg['aircraft'].aircraft_type_id
                                    if return_leg.get('aircraft') else return_aircraft_type)
        else:
            with transaction.atomic():
                flight = Flight(airline=result['airline'])
                if result['trip_type'] == Flight.TripType.ROUND_TRIP:
                    back = _save_round_trip(request, flight, result)
                else:
                    for key, value in result['departure'].items():
                        setattr(flight, key, value)
                    for key, value in _shared_leg_fields(result).items():
                        setattr(flight, key, value)
                    flight.trip_type = Flight.TripType.ONE_WAY
                    flight.trip_role = TripRole.OUTBOUND
                    flight.save()
                    back = None
                _apply_aircraft_status(flight, None)
                if back is not None:
                    _apply_aircraft_status(back, None)
            leg_note = (f" Return leg {back.flight_number} scheduled on "
                        f"{back.departure_time.date():%b %d, %Y}." if back else "")
            log_activity(request.user, "Added flight",
                         f"{flight.flight_number} - {flight.origin} to {flight.destination}")
            messages.success(request, f"Flight {flight.flight_number} added.{leg_note}")
            return redirect('airlines:flight_detail', flight.slug)
    return render(request, 'airlines/flight_form.html',
                  _flight_form_context(airline=airline, airline_fixed=airline_fixed,
                                       aircraft_type=aircraft_type,
                                       return_aircraft_type=return_aircraft_type,
                                       trip_type=posted_trip_type or trip_type,
                                       flight_classification=posted_classification,
                                       posted_data=request.POST if request.method == 'POST' else None))


@manager_required
def update_flight(request, flight_id):
    """Update a schedule, treating a Round Trip as one editable trip.

    Opening either leg lands on the same form: the outbound leg is what gets
    edited, and its return leg is edited alongside it so the two stay a matched
    pair.  Downgrading a Round Trip to a One Way keeps the return flight as a
    standalone schedule instead of deleting it — an operator who already
    advertised that leg should not silently lose it.

    A leg of a connecting journey is edited as the whole journey, so segments
    cannot be reordered or removed one at a time out of context.
    """
    flight = get_object_or_404(
        Flight.objects.select_related('airline', 'aircraft__aircraft_type__manufacturer',
                                      'aircraft__seat_layout__aircraft_type__manufacturer',
                                      'paired_flight__aircraft__seat_layout'),
        pk=flight_id)
    # Editing the return leg edits the trip, so redirect to its outbound partner.
    if flight.is_return_leg:
        return redirect('airlines:update_flight', flight.partner_flight.pk)
    # Editing any leg of a connecting journey edits the journey.
    if flight.itinerary_id:
        return redirect('airlines:update_itinerary', flight.itinerary_id)

    aircraft_type = _query_pk(request, 'aircraft_type')
    return_aircraft_type = _query_pk(request, 'return_aircraft_type')
    return_leg = flight.return_flight
    posted_classification = None
    errors = []
    if request.method == 'POST':
        result, errors = _resolve_flight_schedule(request, flight=flight,
                                                  airline=flight.airline)
        if errors:
            for error in errors:
                messages.error(request, error)
            posted_classification = result['flight_classification']
            departure = result['departure']
            aircraft_type = (departure['aircraft'].aircraft_type_id
                             if departure.get('aircraft') else aircraft_type)
            back = result.get('return_leg') or {}
            return_aircraft_type = (back['aircraft'].aircraft_type_id
                                    if back.get('aircraft') else return_aircraft_type)
        else:
            old_aircraft_id = flight.aircraft_id
            old_back_aircraft_id = return_leg.aircraft_id if return_leg else None
            with transaction.atomic():
                if result['trip_type'] == Flight.TripType.ROUND_TRIP:
                    group = flight.round_trip_group or uuid.uuid4()
                    flight.round_trip_group = group
                    flight.trip_type = Flight.TripType.ROUND_TRIP
                    flight.trip_role = TripRole.OUTBOUND
                    for key, value in result['departure'].items():
                        setattr(flight, key, value)
                    for key, value in _shared_leg_fields(result).items():
                        setattr(flight, key, value)
                    flight.save()
                    leg = result['return_leg']
                    if return_leg is None:
                        return_leg = Flight(
                            airline=flight.airline, trip_role=TripRole.RETURN,
                            round_trip_group=group, paired_flight=flight,
                            **leg, **_shared_leg_fields(result))
                        return_leg.save()
                    else:
                        return_leg.round_trip_group = group
                        for key, value in leg.items():
                            setattr(return_leg, key, value)
                        for key, value in _shared_leg_fields(result).items():
                            setattr(return_leg, key, value)
                        return_leg.save()
                    flight.paired_flight = return_leg
                    flight.save(update_fields=['paired_flight'])
                    return_leg.paired_flight = flight
                    return_leg.save(update_fields=['paired_flight'])
                else:
                    # Downgraded to a one-way: detach the return leg but keep it.
                    # The detached leg keeps its own aircraft, so no airframe is
                    # released here — it is still flying that leg.
                    if return_leg is not None:
                        return_leg.paired_flight = None
                        return_leg.round_trip_group = None
                        return_leg.trip_role = TripRole.OUTBOUND
                        return_leg.trip_type = Flight.TripType.ONE_WAY
                        return_leg.save(update_fields=[
                            'paired_flight', 'round_trip_group',
                            'trip_role', 'trip_type'])
                        return_leg = None
                    flight.trip_type = Flight.TripType.ONE_WAY
                    flight.trip_role = TripRole.OUTBOUND
                    flight.round_trip_group = None
                    flight.paired_flight = None
                    for key, value in result['departure'].items():
                        setattr(flight, key, value)
                    for key, value in _shared_leg_fields(result).items():
                        setattr(flight, key, value)
                    flight.save()
                _apply_aircraft_status(flight, old_aircraft_id)
            if return_leg is not None:
                _apply_aircraft_status(return_leg, old_back_aircraft_id)
            log_activity(request.user, "Updated flight",
                         f"{flight.flight_number} - {flight.origin} to {flight.destination}")
            messages.success(request, "Flight updated.")
            return redirect('airlines:flight_detail', flight.slug)
    context = _flight_form_context(
        flight=flight, aircraft_type=aircraft_type,
        return_aircraft_type=return_aircraft_type,
        flight_classification=posted_classification,
        posted_data=request.POST if request.method == 'POST' else None)
    context['posted_schedule'] = request.POST if request.method == 'POST' else None
    context['form_errors'] = (
        errors if request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        else [])
    return render(request, 'airlines/flight_form.html', context)


def _passenger_profile(user):
    if not user.is_authenticated:
        return {}
    profile = {
        'first_name': user.first_name,
        'middle_name': user.middle_name or user.middle_initial,
        'last_name': user.last_name,
        'email': user.email,
        'phone': user.contact_number,
        'dob': user.date_of_birth.isoformat() if user.date_of_birth else '',
        'gender': {'M': 'male', 'F': 'female'}.get(user.sex, ''),
        'nationality': 'Philippines' if user.nationality == 'FILIPINO' else 'Other',
        'phone_code': '+63',
    }
    return {key: value for key, value in profile.items() if value}


@xframe_options_sameorigin
def passenger_details(request):
    """Prototype passenger details, seat, baggage and insurance page.

    This page is a front-end recreation of the ATRUE booking step that follows
    flight selection. It renders the chosen sample flight alongside the
    passenger forms, the interactive seat map, the 5 kg baggage options, the
    travel insurance plans and the fare summary. Selections live in the page
    state only: nothing is written to the database and no booking or payment is
    created here. All prices and policies are clearly labelled as samples.

    The chosen flight comes from the query string (``origin``, ``destination``,
    ``index``) so a result card can deep-link into this page for any sample
    row; absent parameters fall back to the first sample flight for the route.
    """
    flight_id = request.GET.get('flight_id')
    itinerary_id = request.GET.get('itinerary_id')
    if (flight_id and str(flight_id).isdigit()) or (itinerary_id and str(itinerary_id).isdigit()):
        if itinerary_id and str(itinerary_id).isdigit():
            itinerary = get_object_or_404(FlightItinerary, pk=int(itinerary_id))
            flight = itinerary.first_leg
            if flight is None:
                return HttpResponseBadRequest('This itinerary has no bookable flight segments.')
        else:
            flight = get_object_or_404(
                Flight.objects.select_related(
                    'airline', 'aircraft__aircraft_type__manufacturer',
                    'origin_airport', 'destination_airport', 'itinerary'),
                pk=int(flight_id))
        if flight.itinerary_id:
            legs = flight.itinerary.ordered_legs
            first, last = legs[0], legs[-1]
            route_scope = route_scope_for_legs(legs) or flight.itinerary.route_scope
            duration = flight.itinerary.total_duration_minutes
            stops = flight.itinerary.stops
        else:
            legs = [flight]
            first = last = flight
            route_scope = route_scope_for_legs(legs) or flight.flight_classification
            duration = flight.segment_duration_minutes
            stops = 0
        if route_scope not in (FlightItinerary.RouteScope.DOMESTIC,
                               FlightItinerary.RouteScope.INTERNATIONAL):
            return HttpResponseBadRequest(
                'Flight classification is unavailable because its airport country data is incomplete.')
        return_flight = flight.return_flight if flight.trip_type == Flight.TripType.ROUND_TRIP else None
        priced_legs = list(legs) + ([return_flight] if return_flight else [])
        common_cabins = set(priced_legs[0].cabin_classes) if priced_legs else set()
        for leg in priced_legs[1:]:
            common_cabins.intersection_update(leg.cabin_classes)
        fare_class = (request.GET.get('fare_class') or Flight.FareClass.ECONOMY).strip().upper()
        if fare_class not in common_cabins:
            fare_class = Flight.FareClass.ECONOMY if Flight.FareClass.ECONOMY in common_cabins else next(iter(common_cabins), Flight.FareClass.ECONOMY)
        fare_class_label = dict(FARE_CLASS_CHOICES).get(fare_class, 'Economy')
        currency = flight.itinerary.currency if flight.itinerary_id else 'PHP'
        currency_prefix = '₱' if currency == 'PHP' else f'{currency} '
        booking_fare = (sum((Decimal(leg.fare_for(fare_class) or 0) for leg in legs), Decimal('0'))
                        + (flight.itinerary.service_fee if flight.itinerary_id else Decimal('0'))
                        + (Decimal(return_flight.fare_for(fare_class) or 0) if return_flight else Decimal('0')))
        display_segments = list(legs)
        if return_flight:
            display_segments.append(return_flight)
        selected = {
            'id': flight.pk, 'database_flight': True,
            'airline': flight.airline.name, 'airline_logo': flight.airline.logo_url,
            'flight_number': flight.flight_number,
            'origin_code': first.origin_airport.code if first.origin_airport_id else first.origin_code,
            'origin_city': first.origin_airport.city if first.origin_airport_id else first.origin,
            'origin_airport': first.origin_airport.airport_name if first.origin_airport_id else first.origin,
            'destination_code': last.destination_airport.code if last.destination_airport_id else last.destination_code,
            'destination_city': last.destination_airport.city if last.destination_airport_id else last.destination,
            'destination_airport': last.destination_airport.airport_name if last.destination_airport_id else last.destination,
            'depart_time': timezone.localtime(first.departure_time).strftime('%H:%M'),
            'arrive_time': timezone.localtime(last.arrival_time).strftime('%H:%M'),
            'origin_terminal': first.terminal, 'destination_terminal': last.arrival_terminal,
            'duration_text': format_duration(duration),
            'stops_label': 'Direct' if not stops else f'{stops} stop' + ('s' if stops != 1 else ''),
            'aircraft': flight.aircraft.model_name if flight.aircraft_id else 'Aircraft to be announced',
            'checked_baggage': f'{flight.checked_baggage_kg} kg' if flight.checked_baggage_kg else 'Not specified',
            'cabin_baggage': f'{flight.cabin_baggage_kg} kg' if flight.cabin_baggage_kg else 'Not specified',
            'meal_label': 'Not specified on schedule', 'wifi_label': 'Not specified on schedule',
            'fare_class': fare_class.lower(), 'fare_class_key': fare_class,
            'fare_class_label': fare_class_label,
            'base_fare': float(booking_fare),
            'base_fare_text': f'{currency_prefix}{booking_fare:,.2f}',
            'currency': currency,
            'price': float(booking_fare),
            'trip_type_label': 'Round trip' if return_flight else ('Connecting' if len(legs) > 1 else 'One way'),
            'route_scope': route_scope,
            'cancellation_terms': (
                f"{'Refundable' if flight.itinerary.is_refundable else 'Non-refundable'} fare. "
                f"Cancellation fee: ₱{flight.itinerary.cancellation_fee:,.2f}. "
                f"{'Changes permitted' if flight.itinerary.is_changeable else 'Changes not permitted'}. "
                f"Change fee: ₱{flight.itinerary.change_fee:,.2f}."
                if flight.itinerary_id else
                'Cancellation and change conditions are not configured on this flight record. Confirm the airline fare rules before payment.'
            ),
            'segments': [{
                'flight_number': leg.flight_number,
                'origin_code': leg.origin_airport.code if leg.origin_airport_id else leg.origin_code,
                'destination_code': leg.destination_airport.code if leg.destination_airport_id else leg.destination_code,
                'departure': timezone.localtime(leg.departure_time).strftime('%b %d, %Y %H:%M'),
                'arrival': timezone.localtime(leg.arrival_time).strftime('%b %d, %Y %H:%M'),
                'layover': leg.layover_after_label if leg.next_segment else '',
            } for leg in display_segments],
        }
        class_order = [choice[0] for choice in FARE_CLASS_CHOICES]
        fare_class_options = []
        for cabin_key in sorted(common_cabins, key=class_order.index):
            cabin_fare = sum(
                (Decimal(leg.fare_for(cabin_key) or 0) for leg in legs), Decimal('0'))
            if flight.itinerary_id:
                cabin_fare += flight.itinerary.service_fee
            if return_flight:
                cabin_fare += Decimal(return_flight.fare_for(cabin_key) or 0)
            fare_class_options.append({
                'key': cabin_key,
                'label': dict(FARE_CLASS_CHOICES).get(
                    cabin_key, cabin_key.replace('_', ' ').title()),
                'fare': float(cabin_fare),
                'fare_text': f'{currency_prefix}{cabin_fare:,.2f}',
                'checked_baggage_kg': flight.checked_baggage_kg or None,
            })
        selected['fare_classes'] = fare_class_options
        airline_rules = fare_rules_for_legs(priced_legs)
        passenger_pricing = category_pricing(
            priced_legs, airline_rules, fare_class,
            flight.itinerary.service_fee if flight.itinerary_id else 0)
        pricing_configured = all(rule.is_configured for rule in airline_rules.values())
        international = route_scope == FlightItinerary.RouteScope.INTERNATIONAL
        fare = pd_sample.fare_context(selected)
        fare['currency'] = currency
        fare['taxes_per_passenger'] = 0
        fare['taxes_per_passenger_text'] = '₱0.00'
        fare['baggage_options'] = [
            {'kg': kg, 'price': float(
                baggage_charge_for_kg(flight.baggage_rate, kg)),
            'price_text': f"{currency_prefix}{baggage_charge_for_kg(flight.baggage_rate, kg):,.2f}",
             'label': 'No extra baggage' if not kg else f'{kg} kg'}
            for kg in (0, 5, 10, 15, 20, 25, 30)]
        fare['insurance_plans'] = pd_sample.insurance_options()
        real_map = _seat_map(flight)
        seat_types = _flight_seat_type_prices(
            flight, real_map, currency_prefix)
        fare['seat_types'] = seat_types or [{
            'key': 'standard', 'label': 'Standard Seat', 'price': 0,
            'price_text': f'{currency_prefix}0.00', 'color': '#ffffff'}]
        fare['seat_pricing_note'] = _seat_types_note(fare['seat_types'])
        fare['taxes_per_passenger'] = 0
        seat_maps_by_class = {
            cabin.get('key'): _customer_seat_map(
                real_map, cabin, selected['aircraft'], currency_prefix)
            for cabin in real_map.get('cabins', [])
        }
        seat_map = seat_maps_by_class.get(fare_class)
        if seat_map is None:
            first_cabin = next(iter(real_map.get('cabins', [])), None)
            if first_cabin is not None:
                seat_map = _customer_seat_map(
                    real_map, first_cabin, selected['aircraft'], currency_prefix)
            else:
                seat_map = {'aircraft': selected['aircraft'], 'layout': '',
                            'cabin': 'Economy', 'cabin_pitch': '', 'blocks': [],
                            'letters': [], 'rows': [], 'exit_rows': [], 'front_rows': []}
        return render(request, 'airlines/passenger_details.html', {
            'selected': selected, 'flight': selected, 'fare': fare, 'seat_map': seat_map,
            'seat_maps_by_class': seat_maps_by_class,
            'refund': {'steps': [], 'statuses': []},
            'passenger_pricing': passenger_pricing,
            'pricing_configured': pricing_configured,
            'lap_infants_per_adult': min(
                (rule.max_lap_infants_per_adult
                 for rule in airline_rules.values()), default=1),
            'passenger_profile': _passenger_profile(request.user),
            'default_flight_type': 'INTERNATIONAL' if international else 'DOMESTIC',
            'trip_type': flight.trip_type,
            'return_date': timezone.localtime(return_flight.departure_time).date().isoformat() if return_flight else '',
            'departure_date': timezone.localtime(first.departure_time).date().isoformat(),
            'passengers_param': _passenger_breakdown_param(request.GET.get('passengers', '')),
            'is_sample': False, 'recorded_flight': flight,
        })

    origin_code = (request.GET.get('origin', 'MNL') or 'MNL').strip().upper()[:3]
    destination_code = (
        request.GET.get('destination', 'CEB') or 'CEB'
    ).strip().upper()[:3]
    try:
        index = int(request.GET.get('index', 0))
    except (TypeError, ValueError):
        index = 0

    selected = pd_sample.selected_flight(origin_code, destination_code, index)
    sample_rule = AirlineFareRule.objects.filter(
        airline__code__iexact=selected.get('airline_key', '')).first()
    sample_base_fare = passenger_money(selected.get('price', 0))

    def sample_category_quote(percentage, infant_lap=False):
        fare_amount = passenger_money(sample_base_fare * passenger_money(percentage) / 100)
        if infant_lap:
            fare_amount = Decimal('0.00')
        tax_amount = passenger_money(
            fare_amount * passenger_money(sample_rule.tax_percent if sample_rule else 0) / 100)
        passenger_fee = passenger_money(
            sample_rule.additional_passenger_fee if sample_rule else 0)
        infant_fee = passenger_money(
            sample_rule.infant_lap_fee if sample_rule and infant_lap else 0)
        return {
            'fare': float(fare_amount), 'tax': float(tax_amount),
            'fee': float(passenger_fee), 'infant_fee': float(infant_fee),
            'seat_fare': float(fare_amount), 'seat_tax': float(tax_amount),
            'seat_fee': float(passenger_fee),
            'rules_configured': bool(sample_rule and sample_rule.is_configured),
        }

    sample_pricing = {
        'adult': sample_category_quote(
            sample_rule.adult_fare_percent if sample_rule else 100),
        'child': sample_category_quote(
            sample_rule.child_fare_percent if sample_rule else 100),
        'infant': sample_category_quote(
            sample_rule.infant_seat_fare_percent if sample_rule else 100, True),
    }
    if sample_rule:
        infant_seat_quote = sample_category_quote(sample_rule.infant_seat_fare_percent)
        sample_pricing['infant'].update({
            'seat_fare': infant_seat_quote['fare'],
            'seat_tax': infant_seat_quote['tax'],
            'seat_fee': infant_seat_quote['fee'],
        })
    default_flight_type = 'INTERNATIONAL' if _is_international_route(
        selected) else 'DOMESTIC'

    context = {
        'selected': selected,
        'flight': selected,
            'fare': pd_sample.fare_context(selected),
        'seat_map': pd_sample.seat_map_context(selected.get('aircraft')),
        'seat_maps_by_class': {},
        'refund': pd_sample.refund_context(),
        'passenger_pricing': {
            **sample_pricing,
        },
        'pricing_configured': bool(sample_rule and sample_rule.is_configured),
        'lap_infants_per_adult': (
            sample_rule.max_lap_infants_per_adult if sample_rule else 1),
        'passenger_profile': _passenger_profile(request.user),
        'default_flight_type': default_flight_type,
        'trip_type': request.GET.get('trip_type', 'one-way'),
        'return_date': request.GET.get('return_date', ''),
        'departure_date': request.GET.get('departure_date') or timezone.localdate().isoformat(),
        'passengers_param': _passenger_breakdown_param(request.GET.get('passengers', '')),
        'is_sample': True,
    }
    return render(request, 'airlines/passenger_details.html', context)


def confirm_passenger_details(request):
    """Save a prototype booking summary in the session and continue to payment."""
    if request.method != 'POST':
        return HttpResponseBadRequest('Confirm Details must be submitted from the review screen.')

    try:
        payload = json.loads(request.POST.get('ticket_payload') or '{}')
        if not isinstance(payload, dict):
            raise ValueError('The booking details are invalid.')
        flight_request = payload.get('flight') or {}
        if not isinstance(flight_request, dict):
            raise ValueError('The selected flight is invalid.')
        origin_code = str(flight_request.get('origin_code') or '').upper()[:3]
        destination_code = str(flight_request.get('destination_code') or '').upper()[:3]
        flight_id = str(flight_request.get('id') or '')
        if flight_id.isdigit():
            return _confirm_database_passenger_details(request, payload, int(flight_id))
        flight_rows = sample_results(origin_code, destination_code)
        flight = next((row for row in flight_rows if row['id'] == flight_id), None)
        if flight is None:
            raise ValueError('Please return to flight details and choose a valid flight.')
        sample_airline = Airline.objects.filter(
            code__iexact=flight.get('airline_key', '')).first()
        sample_rule = (
            AirlineFareRule.objects.filter(airline=sample_airline).first()
            if sample_airline else None)
        if not sample_rule or not sample_rule.is_configured:
            raise ValueError(
                'A System Administrator must verify this airline’s fare rules before checkout.')

        passengers = payload.get('passengers')
        if not isinstance(passengers, list) or not passengers or len(passengers) > 19:
            raise ValueError('The passenger list is invalid.')
        origin_country = str(flight.get('origin_country') or '').strip().casefold()
        destination_country = str(flight.get('destination_country') or '').strip().casefold()
        flight_type = 'DOMESTIC' if origin_country and origin_country == destination_country else 'INTERNATIONAL'
        international = flight_type == 'INTERNATIONAL'
        passenger_counts = {'adult': 0, 'child': 0, 'infant': 0}
        try:
            sample_travel_date = date.fromisoformat(
                str(payload.get('departure_date') or ''))
        except ValueError:
            raise ValueError('A valid departure date is required to classify passengers.')
        passenger_rows = []
        seat_map = pd_sample.seat_map_context(flight.get('aircraft'))
        seat_lookup = {
            seat['number']: seat
            for row in seat_map['rows'] for seat in row['seats']
        }
        used_seats = set()
        for item in passengers:
            if not isinstance(item, dict):
                raise ValueError('The passenger list is invalid.')
            category = str(item.get('category') or '')
            if category not in passenger_counts:
                raise ValueError('A passenger type is invalid.')
            name = str(item.get('name') or '').strip()[:120]
            if not name:
                raise ValueError('Enter a name for every passenger.')
            details = item.get('details') or {}
            if not isinstance(details, dict):
                raise ValueError('Passenger details are invalid.')
            classification_value = str(details.get('classification') or category).strip().lower()
            if classification_value not in {'adult', 'child', 'infant', 'senior', 'pwd'}:
                raise ValueError('Select a valid passenger classification.')
            required_fields = ('email', 'phone', 'dob', 'gender', 'nationality')
            if any(not str(details.get(field) or '').strip() for field in required_fields):
                raise ValueError('Complete all required passenger details.')
            email = str(details.get('email') or '').strip()
            try:
                validate_email(email)
            except ValidationError:
                raise ValueError('Enter a valid passenger email address.')
            try:
                dob = date.fromisoformat(str(details.get('dob') or ''))
            except (TypeError, ValueError):
                raise ValueError('Enter a valid passenger date of birth.')
            try:
                age = age_on_date(dob, sample_travel_date)
            except ValueError:
                raise ValueError('Passenger date of birth must be on or before departure.')
            expected_category = category_for_age(age)
            suggested_classification = 'infant' if age < 2 else ('child' if age < 12 else ('senior' if age >= 60 else 'adult'))
            classification_matches_age = (
                classification_value == 'pwd'
                or (age >= 60 and classification_value in {'adult', 'senior'})
                or classification_value == suggested_classification
            )
            if age < 0 or category != expected_category or not classification_matches_age:
                raise ValueError('Passenger category or classification does not match the date of birth.')
            if international and not all(str(details.get(field) or '').strip()
                                          for field in ('passport', 'passport_country', 'passport_expiry')):
                raise ValueError('Passport number, issuing country and expiry are required for international flights.')
            if international:
                try:
                    passport_expiry = date.fromisoformat(str(details.get('passport_expiry') or ''))
                except ValueError:
                    raise ValueError('Enter a valid passport expiry date.')
                if passport_expiry <= sample_travel_date:
                    raise ValueError('The passport must be valid through the departure date.')
            try:
                baggage_kg = int(item.get('baggage_kg') or 0)
            except (TypeError, ValueError):
                raise ValueError('The baggage selection is invalid.')
            baggage_option = next(
                (option for option in pd_sample.BAGGAGE_OPTIONS
                 if option[0] == baggage_kg), None)
            if baggage_option is None:
                raise ValueError('The baggage selection is invalid.')
            infant_option = str(item.get('infant_travel_option') or 'lap').strip().lower()
            if category == 'infant' and infant_option not in ('lap', 'seat'):
                raise ValueError('Choose whether the infant will travel on a lap or in their own seat.')
            if category != 'infant':
                infant_option = 'seat'
            seat_number = str(item.get('seat') or '').strip().upper()
            if category == 'infant' and infant_option == 'lap' and seat_number:
                raise ValueError('A lap infant cannot occupy a separate seat.')
            requires_seat = category == 'child' or (
                category == 'infant' and infant_option == 'seat')
            if requires_seat and not seat_number:
                raise ValueError('Children and infants with their own seat must have a separate seat assignment.')
            if seat_number:
                seat = seat_lookup.get(seat_number)
                if not seat or seat['taken'] or seat_number in used_seats:
                    raise ValueError('One or more selected seats are unavailable. Please choose again.')
                used_seats.add(seat_number)
            passenger_counts[category] += 1
            lap_infant = category == 'infant' and infant_option == 'lap'
            fare_percent = (
                sample_rule.adult_fare_percent if category == 'adult' else
                sample_rule.child_fare_percent if category == 'child' else
                sample_rule.infant_seat_fare_percent)
            passenger_fare = passenger_money(
                Decimal(str(flight['price'])) * Decimal(fare_percent) / Decimal('100'))
            if lap_infant:
                passenger_fare = Decimal('0.00')
            passenger_tax = passenger_money(
                passenger_fare * Decimal(sample_rule.tax_percent) / Decimal('100'))
            passenger_fee = passenger_money(sample_rule.additional_passenger_fee)
            infant_fee = passenger_money(sample_rule.infant_lap_fee) if lap_infant else Decimal('0.00')
            passenger_rows.append({
                'name': name,
                'category': category,
                'category_label': dict((key, label) for key, label, _hint
                                       in pd_sample.PASSENGER_CATEGORIES)[category],
                'infant_travel_option': infant_option if category == 'infant' else '',
                'seat': seat_number or 'No seat',
                'seat_category': seat_lookup[seat_number]['category_label'] if seat_number else '',
                'seat_price': seat_lookup[seat_number]['price'] if seat_number else 0,
                'extra_baggage_kg': baggage_kg,
                'extra_baggage_charge': baggage_option[1],
                'baggage': baggage_option[1],
                'fare': float(passenger_fare),
                'taxes': float(passenger_tax),
                'airline_fees': float(passenger_fee),
                'infant_fee': float(infant_fee),
                'insurance_charge': 0,
                'details': {
                    'email': email,
                    'phone_code': str(details.get('phone_code') or '+63')[:6],
                    'phone': str(details.get('phone') or '').strip()[:20],
                    'dob': str(details.get('dob') or '')[:10],
                    'gender': str(details.get('gender') or '')[:20],
                    'nationality': str(details.get('nationality') or '')[:80],
                    'passport': str(details.get('passport') or '').strip()[:40],
                    'first_name': str(details.get('first_name') or '').strip()[:100],
                    'middle_name': str(details.get('middle_name') or '').strip()[:100],
                    'last_name': str(details.get('last_name') or '').strip()[:100],
                    'classification': classification_value,
                },
            })
        lap_infant_count = sum(
            row['category'] == 'infant' and row['infant_travel_option'] == 'lap'
            for row in passenger_rows)
        if (passenger_counts['adult'] < 1
                or lap_infant_count > passenger_counts['adult'] * sample_rule.max_lap_infants_per_adult):
            raise ValueError(
                f'Each adult may accompany up to {sample_rule.max_lap_infants_per_adult} lap infant(s).')
        if (passenger_counts['adult'] > pd_sample.MAX_ADULTS
                or passenger_counts['child'] > pd_sample.MAX_CHILDREN
                or passenger_counts['infant'] > pd_sample.MAX_INFANTS):
            raise ValueError('The passenger count is invalid.')

        insurance_key = str(payload.get('insurance_key') or 'none')
        insurance_plan = next((item for item in pd_sample.INSURANCE_PLANS
                               if item[0] == insurance_key), None)
        if insurance_plan is None:
            raise ValueError('The selected extras are invalid.')
        if insurance_plan[2] > 0 and not payload.get('insurance_terms_acknowledged'):
            raise ValueError('Please acknowledge the insurance terms before selecting coverage.')
        insurance_per_passenger = (
            passenger_money(insurance_plan[2])
            if pd_sample.INSURANCE_CHARGE_BASIS == 'per_passenger'
            else passenger_money(insurance_plan[2] / len(passenger_rows)))
        for row in passenger_rows:
            row['insurance_charge'] = float(insurance_per_passenger)
            row['insurance'] = float(insurance_per_passenger)
            row['seat_charge'] = row['seat_price']
            row['total'] = float(sum((
                Decimal(str(row['fare'])), Decimal(str(row['taxes'])),
                Decimal(str(row['airline_fees'])), Decimal(str(row['infant_fee'])),
                Decimal(str(row['extra_baggage_charge'])),
                Decimal(str(row['seat_price'])), insurance_per_passenger,
            ), Decimal('0.00')))
        if not payload.get('policy_acknowledged'):
            raise ValueError('Please acknowledge the cancellation and refund policy.')

        passenger_total = len(passenger_rows)
        base_fare = sum(row['fare'] for row in passenger_rows)
        taxes = sum(row['taxes'] for row in passenger_rows)
        airline_fees = sum(row['airline_fees'] for row in passenger_rows)
        infant_fees = sum(row['infant_fee'] for row in passenger_rows)
        baggage_total = sum(row['extra_baggage_charge'] for row in passenger_rows)
        baggage_kg_total = sum(row['extra_baggage_kg'] for row in passenger_rows)
        insurance_total = sum(row['insurance_charge'] for row in passenger_rows)
        seat_total = sum(row['seat_price'] for row in passenger_rows)
        total = sum(row['total'] for row in passenger_rows)

        departure_date = ''
        arrival_date = ''
        departure_date = sample_travel_date.strftime('%B %d, %Y')
        arrival_date = (sample_travel_date + timedelta(
            days=1 if flight['overnight'] else 0)).strftime('%B %d, %Y')

        ticket = {
            'booking_reference': 'ATR-' + uuid.uuid4().hex[:8].upper(),
            'status': 'Details confirmed (simulation)',
            'issued_on': timezone.localdate().strftime('%B %d, %Y'),
            'flight': {
                'airline': flight['airline'],
                'logo': flight.get('airline_logo', ''),
                'number': flight['flight_number'],
                'origin_code': flight['origin_code'],
                'origin_city': flight['origin_city'],
                'origin_airport': flight['origin_airport'],
                'destination_code': flight['destination_code'],
                'destination_city': flight['destination_city'],
                'destination_airport': flight['destination_airport'],
                'departure_date': departure_date,
                'arrival_date': arrival_date,
                'departure_time': flight['depart_time'],
                'arrival_time': flight['arrive_time'],
                'stops': flight['stops_label'],
                'aircraft': flight['aircraft'],
                'cabin': 'Economy Class',
                'checked_baggage': flight['checked_baggage'],
                'cabin_baggage': flight['cabin_baggage'],
            },
            'passengers': passenger_rows,
            'extras': {
                'extra_baggage_kg': baggage_kg_total,
                'insurance': insurance_plan[1],
                'insurance_terms_acknowledged': bool(payload.get('insurance_terms_acknowledged')),
                'policy_acknowledged': bool(payload.get('policy_acknowledged')),
            },
            'fare': {
                'passenger_count': passenger_total,
                'base_fare': base_fare,
                'taxes': taxes,
                'airline_fees': airline_fees,
                'infant_fees': infant_fees,
                'baggage': baggage_total,
                'insurance': insurance_total,
                'seats': seat_total,
                'total': total,
            },
        }
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        return HttpResponseBadRequest(str(exc) or 'The booking details are invalid.')

    request.session['airlines_passenger_ticket'] = ticket
    from simulation.completion import record_actor_task_event
    from simulation.task_routing import TASK_ASSIGNMENT_SESSION_KEY

    record_actor_task_event(
        request.user, 'PASSENGER_INFORMATION_SAVED',
        task_assignment_id=request.session.get(TASK_ASSIGNMENT_SESSION_KEY),
    )
    return redirect('airlines:passenger_payment')


def _database_ticket_context(booking, order, flight, passengers, total,
                             baggage_charge, insurance_charge, fare_class, legs):
    first_leg, last_leg = legs[0], legs[-1]
    departure = timezone.localtime(first_leg.departure_time)
    arrival = timezone.localtime(last_leg.arrival_time)
    stops = flight.itinerary.stops if flight.itinerary_id else 0
    stops_label = ('Direct' if not stops
                   else f'{stops} stop' + ('s' if stops != 1 else ''))
    cabin = dict(FARE_CLASS_CHOICES).get(
        fare_class, fare_class.replace('_', ' ').title())
    origin_airport = first_leg.origin_airport if first_leg.origin_airport_id else None
    destination_airport = last_leg.destination_airport if last_leg.destination_airport_id else None
    return {
        'is_database': True,
        'order_id': order.pk,
        'booking_id': booking.pk,
        'booking_reference': booking.booking_reference,
        'status': 'Awaiting payment',
        'issued_on': timezone.localdate().strftime('%B %d, %Y'),
        'flight': {
            'airline': flight.airline.name,
            'logo_url': flight.airline.logo_url,
            'number': flight.flight_number,
            'origin_code': (origin_airport.code if origin_airport
                            else first_leg.origin_code),
            'origin_city': (origin_airport.city if origin_airport
                            else first_leg.origin),
            'origin_airport': (origin_airport.airport_name if origin_airport
                               else first_leg.origin),
            'destination_code': (destination_airport.code if destination_airport
                                 else last_leg.destination_code),
            'destination_city': (destination_airport.city if destination_airport
                                 else last_leg.destination),
            'destination_airport': (destination_airport.airport_name if destination_airport
                                    else last_leg.destination),
            'departure_date': departure.strftime('%B %d, %Y'),
            'arrival_date': arrival.strftime('%B %d, %Y'),
            'departure_time': departure.strftime('%H:%M'),
            'arrival_time': arrival.strftime('%H:%M'),
            'stops': stops_label,
            'aircraft': (flight.aircraft.model_name if flight.aircraft_id
                         else 'Aircraft to be announced'),
            'cabin': cabin,
            'checked_baggage': (f'{flight.checked_baggage_kg} kg'
                                if flight.checked_baggage_kg else 'Not specified'),
            'cabin_baggage': (f'{flight.cabin_baggage_kg} kg'
                              if flight.cabin_baggage_kg else 'Not specified'),
        },
        'passengers': [
            {'name': passenger['name'], 'category': passenger['category'],
             'infant_travel_option': passenger['infant_travel_option'],
             'seat': passenger['seat'],
             'fare': float(passenger['pricing']['fare']),
             'taxes': float(passenger['pricing']['tax']),
             'airline_fees': float(passenger['pricing']['fee']),
             'infant_fee': float(passenger['pricing']['infant_fee']),
             'baggage': float(passenger['extra_baggage_charge']),
             'extra_baggage_kg': float(passenger['extra_baggage_kg']),
             'extra_baggage_charge': float(passenger['extra_baggage_charge']),
             'seat_charge': float(passenger['pricing']['seat']),
             'insurance': float(passenger['pricing']['insurance']),
             'insurance_charge': float(passenger['pricing']['insurance']),
             'total': float(passenger['pricing']['total'])}
            for passenger in passengers
        ],
        'extras': {
            'insurance': booking.travel_insurance_plan or 'No insurance',
        },
        'fare': {
            'passenger_count': len(passengers),
            'base_fare': float(sum(
                (passenger['pricing']['fare'] for passenger in passengers), Decimal('0.00'))),
            'taxes': float(sum(
                (passenger['pricing']['tax'] for passenger in passengers), Decimal('0.00'))),
            'airline_fees': float(sum(
                (passenger['pricing']['fee'] for passenger in passengers), Decimal('0.00'))),
            'infant_fees': float(sum(
                (passenger['pricing']['infant_fee'] for passenger in passengers), Decimal('0.00'))),
            'baggage': float(Decimal(baggage_charge or 0)),
            'insurance': float(Decimal(insurance_charge or 0)),
            'insurance_plan': booking.travel_insurance_plan,
            'seats': float(Decimal(booking.seat_selection or 0)),
            'total': float(total),
        },
    }


def _confirm_database_passenger_details(request, payload, flight_id):
    """Persist a selected ATRUE flight booking using server-owned schedule data."""
    if not request.user.is_authenticated:
        return redirect('accounts:login')
    flight = get_object_or_404(
        Flight.objects.select_related('airline', 'itinerary', 'paired_flight'),
        pk=flight_id)
    if flight.itinerary_id and flight.itinerary.currency != 'PHP':
        return HttpResponseBadRequest(
            'ATRUE checkout currently supports PHP for flight bookings. This itinerary uses a different currency.')
    if not resource_is_bookable(flight) or flight.status not in (
            Flight.Status.SCHEDULED, Flight.Status.DELAYED):
        return HttpResponseBadRequest('This flight is no longer available to book.')

    # The posted classification and all posted prices are deliberately ignored.
    # The record's administrator-maintained classification controls documents.
    classification = (route_scope_for_legs(flight.itinerary.ordered_legs)
                      if flight.itinerary_id else route_scope_for_legs([flight]))
    classification = classification or (flight.itinerary.route_scope if flight.itinerary_id
                                         else flight.flight_classification)
    if classification not in (FlightItinerary.RouteScope.DOMESTIC,
                               FlightItinerary.RouteScope.INTERNATIONAL):
        return HttpResponseBadRequest('The selected flight has no valid administrator classification.')
    international = classification == FlightItinerary.RouteScope.INTERNATIONAL
    passengers = payload.get('passengers')
    if not isinstance(passengers, list) or not passengers or len(passengers) > 19:
        return HttpResponseBadRequest('The passenger list is invalid.')

    counts = {'adult': 0, 'child': 0, 'infant': 0}
    cleaned = []
    travel_date = timezone.localtime(flight.departure_time).date()
    for index, item in enumerate(passengers):
        if not isinstance(item, dict) or item.get('category') not in counts:
            return HttpResponseBadRequest('A passenger category is invalid.')
        category = item['category']
        details = item.get('details') or {}
        if not isinstance(details, dict):
            return HttpResponseBadRequest('Passenger details are invalid.')
        name = ' '.join(str(details.get('full_name') or item.get('name') or '').split())[:200]
        parts = name.split()
        first_name = str(details.get('first_name') or (parts[0] if parts else '')).strip()[:100]
        last_name = str(details.get('last_name') or (parts[-1] if len(parts) > 1 else '')).strip()[:100]
        middle_name = str(details.get('middle_name') or (' '.join(parts[1:-1]) if len(parts) > 2 else '')).strip()[:100]
        if not first_name or not last_name or not all(str(details.get(key) or '').strip() for key in ('dob', 'gender', 'nationality')):
            return HttpResponseBadRequest('Enter each passenger name, birth date, gender and nationality.')
        try:
            dob = date.fromisoformat(str(details['dob']))
        except (TypeError, ValueError):
            return HttpResponseBadRequest('Enter a valid passenger birth date.')
        try:
            age = age_on_date(dob, travel_date)
        except ValueError:
            return HttpResponseBadRequest('Passenger date of birth must be on or before departure.')
        expected = category_for_age(age)
        if expected != category:
            return HttpResponseBadRequest('Passenger category does not match age on the departure date.')
        classification_value = str(details.get('classification') or category).strip().lower()
        allowed_classifications = {'adult', 'child', 'infant', 'senior', 'pwd'}
        suggested_classification = 'infant' if age < 2 else ('child' if age < 12 else ('senior' if age >= 60 else 'adult'))
        classification_matches_age = (
            classification_value == 'pwd'
            or (age >= 60 and classification_value in {'adult', 'senior'})
            or classification_value == suggested_classification
        )
        if classification_value not in allowed_classifications or not classification_matches_age:
            return HttpResponseBadRequest('Passenger classification does not match the date of birth.')
        try:
            email = str(details.get('email') or '').strip()
            validate_email(email)
        except ValidationError:
            return HttpResponseBadRequest('Enter a valid booking contact email.')
        phone_code = str(details.get('phone_code') or '+63')
        phone_value = str(details.get('phone') or '')
        if not re.fullmatch(r'\d{7,15}', phone_value):
            return HttpResponseBadRequest('Enter a valid booking contact number.')
        phone = (phone_code + ' ' + phone_value).strip()[:40]
        passport = str(details.get('passport') or '').strip()[:50]
        passport_country = str(details.get('passport_country') or '').strip()[:100]
        passport_expiry = None
        if international:
            if not passport or not passport_country or not details.get('passport_expiry'):
                return HttpResponseBadRequest('Passport number, issuing country and expiry are required for this international flight.')
            try:
                passport_expiry = date.fromisoformat(str(details['passport_expiry']))
            except (TypeError, ValueError):
                return HttpResponseBadRequest('Enter a valid passport expiry date.')
            if passport_expiry <= travel_date:
                return HttpResponseBadRequest('The passport must be valid through the departure date.')
        try:
            baggage_kg = int(item.get('baggage_kg') or 0)
        except (TypeError, ValueError):
            return HttpResponseBadRequest('The baggage selection is invalid.')
        if baggage_kg not in (0, 5, 10, 15, 20, 25, 30):
            return HttpResponseBadRequest('The baggage selection is invalid.')
        counts[category] += 1
        infant_option = str(item.get('infant_travel_option') or 'lap').strip().lower()
        if category == 'infant' and infant_option not in ('lap', 'seat'):
            return HttpResponseBadRequest('Choose whether the infant will travel on a lap or in their own seat.')
        if category == 'infant' and infant_option == 'lap' and item.get('seat'):
            return HttpResponseBadRequest('A lap infant cannot occupy a separate seat.')
        if category != 'infant':
            infant_option = 'seat'
        cleaned.append({
            'category': category, 'name': name,
            'infant_travel_option': infant_option,
            'first_name': first_name, 'middle_name': middle_name, 'last_name': last_name,
            'classification': classification_value,
            'dob': dob, 'gender': str(details.get('gender') or '')[:20],
            'nationality': str(details.get('nationality') or '')[:100],
            'email': email, 'phone': phone, 'phone_code': phone_code,
            'phone_value': phone_value, 'passport': passport,
            'passport_country': passport_country, 'passport_expiry': passport_expiry,
            'extra_baggage_kg': baggage_kg,
            'seat': str(item.get('seat') or '').strip().upper()
                if category != 'infant' or infant_option == 'seat' else '',
        })
    if counts['adult'] < 1:
        return HttpResponseBadRequest('At least one adult passenger is required.')
    if counts['adult'] > pd_sample.MAX_ADULTS or counts['child'] > pd_sample.MAX_CHILDREN or counts['infant'] > pd_sample.MAX_INFANTS:
        return HttpResponseBadRequest('The passenger count is above the booking limit.')
    insurance_key = str(payload.get('insurance_key') or 'none')
    insurance_plan = next(
        (plan for plan in pd_sample.INSURANCE_PLANS if plan[0] == insurance_key),
        None,
    )
    if insurance_plan is None:
        return HttpResponseBadRequest('The selected travel insurance plan is invalid.')
    if insurance_plan[2] > 0 and not payload.get('insurance_terms_acknowledged'):
        return HttpResponseBadRequest(
            'Acknowledge the travel insurance terms before continuing.')
    if not payload.get('policy_acknowledged'):
        return HttpResponseBadRequest('Acknowledge the cancellation and refund policy before continuing.')

    selected_seats = [row['seat'] for row in cleaned if row['seat']]
    if len(selected_seats) != len(set(selected_seats)):
        return HttpResponseBadRequest('Each passenger must have a different seat.')
    return_flight = flight.return_flight if flight.trip_type == Flight.TripType.ROUND_TRIP else None
    legs = flight.itinerary.ordered_legs if flight.itinerary_id else [flight]
    seat_flights = list(legs) + ([return_flight] if return_flight else [])
    fare_class = str((payload.get('flight') or {}).get('fare_class_key') or Flight.FareClass.ECONOMY).strip().upper()
    priced_legs = list(legs) + ([return_flight] if return_flight else [])
    if (fare_class not in dict(FARE_CLASS_CHOICES)
            or any(fare_class not in leg.cabin_classes for leg in priced_legs)):
        return HttpResponseBadRequest('The selected cabin is no longer available for every flight segment.')
    airline_rules = fare_rules_for_legs(priced_legs)
    if any(not airline_rules[leg.airline_id].is_configured for leg in priced_legs):
        return HttpResponseBadRequest(
            'An administrator must verify and configure the fare rules for every airline before checkout.')
    lap_infant_limit = min(
        airline_rules[leg.airline_id].max_lap_infants_per_adult for leg in priced_legs)
    lap_infant_count = sum(
        passenger['category'] == 'infant' and passenger['infant_travel_option'] == 'lap'
        for passenger in cleaned)
    if lap_infant_count > counts['adult'] * lap_infant_limit:
        return HttpResponseBadRequest(
            f'Each adult may accompany up to {lap_infant_limit} lap infant(s) on this flight.')
    for passenger in cleaned:
        needs_seat = passenger['category'] == 'child' or (
            passenger['category'] == 'infant' and passenger['infant_travel_option'] == 'seat')
        if needs_seat and not passenger['seat']:
            return HttpResponseBadRequest(
                'Children and infants with their own seat must have a separate seat assignment.')
    seat_quotes = {}
    seat_charge = Decimal('0.00')
    for seat_flight in seat_flights:
        resolved, seat_error = _seat_selection(seat_flight, selected_seats, fare_class)
        if seat_error:
            return HttpResponseBadRequest(seat_error)
        for number, quote in resolved.items():
            seat_quotes[(seat_flight.pk, number)] = quote
            seat_charge += Decimal(quote['price'] or 0)
        if set(selected_seats).intersection(_booked_seat_numbers(seat_flight)):
            return HttpResponseBadRequest('One or more selected seats have just been reserved. Please choose again.')

    from django.db import IntegrityError
    from transactions.cart import create_single_booking_order
    for passenger in cleaned:
        passenger['extra_baggage_charge'] = baggage_charge_for_kg(
            flight.baggage_rate, passenger['extra_baggage_kg'])
        passenger['pricing'], passenger['leg_pricing'] = {
            'fare': Decimal('0.00'), 'tax': Decimal('0.00'),
            'fee': Decimal('0.00'), 'infant_fee': Decimal('0.00'),
            'baggage': passenger['extra_baggage_charge'],
            'insurance': Decimal(insurance_plan[2]),
            'seat': Decimal('0.00'),
        }, []
        for leg_index, leg in enumerate(priced_legs):
            _total_quote, leg_quotes = quote_passenger_legs(
                [leg], airline_rules, passenger['category'],
                passenger['infant_travel_option'], fare_class)
            quote = leg_quotes[0]
            if flight.itinerary_id and leg_index == 0:
                quote['fee'] += passenger_money(flight.itinerary.service_fee)
            passenger['leg_pricing'].append(quote)
            for key in ('fare', 'tax', 'fee', 'infant_fee'):
                passenger['pricing'][key] += quote[key]
    baggage_charge = sum(
        (passenger['extra_baggage_charge'] for passenger in cleaned),
        Decimal('0.00'))
    baggage_kg_total = sum(
        passenger['extra_baggage_kg'] for passenger in cleaned)
    insurance_charge = sum(
        (passenger['pricing']['insurance'] for passenger in cleaned), Decimal('0.00'))
    items = []

    def add_bill_item(label, description, amount):
        amount = passenger_money(amount)
        if amount:
            items.append({
                'label': label, 'description': description,
                'quantity': 1, 'rate': amount, 'amount': amount,
            })

    for passenger in cleaned:
        for leg_index, leg in enumerate(priced_legs):
            quote = passenger['leg_pricing'][leg_index]
            suffix = f"{passenger['name']} · {leg.flight_number}"
            add_bill_item(
                f"Passenger fare — {passenger['category'].title()}",
                suffix, quote['fare'])
            add_bill_item('Airline tax', suffix, quote['tax'])
            add_bill_item('Airline passenger fee', suffix, quote['fee'])
            add_bill_item('Infant on-lap fee', suffix, quote['infant_fee'])
        add_bill_item(
            'Extra baggage',
            f"{passenger['name']} · {passenger['extra_baggage_kg']} kg",
            passenger['extra_baggage_charge'])
        add_bill_item(
            f'Travel insurance — {insurance_plan[1]}',
            passenger['name'], passenger['pricing']['insurance'])
        if passenger['seat']:
            seat_total = Decimal('0.00')
            seat_labels = []
            for seat_flight in seat_flights:
                quote = seat_quotes.get((seat_flight.pk, passenger['seat']))
                if quote:
                    seat_total += Decimal(quote['price'] or 0)
                    seat_labels.append(f"{seat_flight.flight_number} {quote['label']}")
            passenger['pricing']['seat'] = passenger_money(seat_total)
            add_bill_item(
                f"Seat selection — {passenger['name']} ({passenger['seat']})",
                ' · '.join(seat_labels), seat_total)
    total = bill_items_total(items)
    for passenger in cleaned:
        passenger['pricing']['total'] = sum(
            passenger['pricing'].values(), Decimal('0.00'))
    try:
        with transaction.atomic():
            list(Flight.objects.select_for_update().filter(pk__in=[leg.pk for leg in seat_flights]))
            for seat_flight in seat_flights:
                if set(selected_seats).intersection(_booked_seat_numbers(seat_flight)):
                    raise ValueError('One or more selected seats have just been reserved. Please choose again.')
            booking = Booking.objects.create(
                flight=flight, return_flight=return_flight,
                itinerary=flight.itinerary if flight.itinerary_id else None,
                passenger=request.user,
                status=Booking.Status.PENDING,
                trip_type=flight.trip_type,
                return_date=return_flight.departure_time.date() if return_flight else None,
                extra_baggage=baggage_charge, extra_baggage_kg=baggage_kg_total,
                seat_selection=seat_charge,
                travel_insurance_plan=(
                    insurance_plan[1] if insurance_plan[0] != 'none' else ''),
                cancellation_policy_acknowledged=True,
                cancellation_policy_acknowledged_at=timezone.now(),
                payer_name=request.user.get_full_name() or request.user.username,
                payer_contact=cleaned[0]['phone'], total_bill=total,
                travel_document_type='PASSPORT' if international else '',
                travel_document_number=cleaned[0]['passport'] if international else '',
            )
            for index, passenger in enumerate(cleaned):
                for leg_index, leg in enumerate(legs):
                    quote = seat_quotes.get((leg.pk, passenger['seat']), {})
                    fare_quote = passenger['leg_pricing'][leg_index]
                    Booking.BookingSeat.objects.create(
                        booking=booking, passenger_name=passenger['name'],
                        seat_number=passenger['seat'],
                        flight=leg if flight.itinerary_id else None,
                        segment=TripSegment.DEPARTURE,
                        fare_class=fare_class,
                        seat_type=quote.get('code', ''),
                        seat_type_label=quote.get('label', ''),
                        seat_price=quote.get('price', 0),
                        extra_baggage_kg=passenger['extra_baggage_kg'] if leg_index == 0 else 0,
                        extra_baggage_charge=passenger['extra_baggage_charge'] if leg_index == 0 else 0,
                        passenger_category=passenger['category'],
                        infant_travel_option=passenger['infant_travel_option'],
                        passenger_classification=passenger['classification'],
                        first_name=passenger['first_name'], middle_name=passenger['middle_name'],
                        last_name=passenger['last_name'], date_of_birth=passenger['dob'],
                        gender=passenger['gender'], nationality=passenger['nationality'],
                        contact_email=passenger['email'],
                        contact_number=passenger['phone'],
                        passenger_fare_amount=fare_quote['fare'],
                        passenger_tax_amount=fare_quote['tax'],
                        passenger_fee_amount=fare_quote['fee'],
                        infant_fee_amount=fare_quote['infant_fee'],
                        passenger_insurance_amount=(
                            passenger['pricing']['insurance'] if leg_index == 0 else 0),
                        travel_document_type='PASSPORT' if international else '',
                        travel_document_number=passenger['passport'],
                        passport_issuing_country=passenger['passport_country'],
                        passport_expiry_date=passenger['passport_expiry'],
                    )
                if return_flight:
                    quote = seat_quotes.get((return_flight.pk, passenger['seat']), {})
                    fare_quote = passenger['leg_pricing'][len(legs)]
                    Booking.BookingSeat.objects.create(
                        booking=booking, passenger_name=passenger['name'], seat_number=passenger['seat'],
                        segment=TripSegment.RETURN, fare_class=fare_class,
                        seat_type=quote.get('code', ''),
                        seat_type_label=quote.get('label', ''),
                        seat_price=quote.get('price', 0),
                        extra_baggage_kg=0, extra_baggage_charge=0,
                        passenger_category=passenger['category'],
                        infant_travel_option=passenger['infant_travel_option'],
                        passenger_fare_amount=fare_quote['fare'],
                        passenger_tax_amount=fare_quote['tax'],
                        passenger_fee_amount=fare_quote['fee'],
                        infant_fee_amount=fare_quote['infant_fee'],
                        first_name=passenger['first_name'],
                        passenger_classification=passenger['classification'],
                        middle_name=passenger['middle_name'], last_name=passenger['last_name'],
                        date_of_birth=passenger['dob'], gender=passenger['gender'],
                        nationality=passenger['nationality'],
                        contact_email=passenger['email'],
                        contact_number=passenger['phone'],
                        travel_document_type='PASSPORT' if international else '',
                        travel_document_number=passenger['passport'],
                        passport_issuing_country=passenger['passport_country'],
                        passport_expiry_date=passenger['passport_expiry'],
                    )
            create_bill(service='flight', customer=request.user, items=items, booking=booking)
            order = create_single_booking_order(
                request=request, booking=booking, service='flight', amount=total,
                payment_method='GCASH', pay_later=True,
                description=f'{flight.flight_number} · {len(cleaned)} passenger(s)', items=items)
    except (IntegrityError, ValueError) as exc:
        return HttpResponseBadRequest(str(exc) or 'A selected seat is no longer available.')
    from simulation.completion import complete_guest_booking
    from simulation.task_routing import TASK_ASSIGNMENT_SESSION_KEY

    complete_guest_booking(
        request.user,
        task_assignment_id=request.session.get(TASK_ASSIGNMENT_SESSION_KEY),
        booking_reference=booking.booking_reference,
    )
    from simulation.completion import record_actor_task_event
    record_actor_task_event(
        request.user, 'PASSENGER_INFORMATION_SAVED',
        task_assignment_id=request.session.get(TASK_ASSIGNMENT_SESSION_KEY),
        booking_reference=booking.booking_reference,
    )
    record_actor_task_event(
        request.user, 'PASSENGER_SEAT_SELECTED',
        task_assignment_id=request.session.get(TASK_ASSIGNMENT_SESSION_KEY),
        booking_reference=booking.booking_reference,
    )
    request.session['airlines_passenger_ticket'] = _database_ticket_context(
        booking, order, flight, cleaned, total, baggage_charge,
        insurance_charge, fare_class, legs)
    return redirect('airlines:passenger_payment')


def passenger_payment(request):
    """Render the session-backed simulated payment page for a flight preview."""
    ticket = request.session.get('airlines_passenger_ticket')
    if not ticket:
        messages.info(request, 'Review your passenger and seat details before payment.')
        return redirect('airlines:passenger_details')
    if ticket.get('payment_status'):
        return redirect('airlines:passenger_payment_confirmation')
    return render(request, 'airlines/passenger_payment.html', {'ticket': ticket})


def _complete_database_passenger_payment(request, ticket, method, method_label):
    from transactions.models import Payment, TravelOrder

    method_codes = {
        'card': 'CREDIT_CARD',
        'credit_card': 'CREDIT_CARD',
        'debit_card': 'DEBIT_CARD',
        'gcash': 'GCASH',
        'maya': 'MAYA',
        'bank': 'BANK_TRANSFER',
        'bank_transfer': 'BANK_TRANSFER',
        'paypal': 'PAYPAL',
        'otc': 'QR_PH',
        'qr_ph': 'QR_PH',
    }
    order = get_object_or_404(
        TravelOrder, pk=ticket.get('order_id'), customer=request.user)
    booking = get_object_or_404(
        Booking, pk=ticket.get('booking_id'), passenger=request.user)
    bill = bill_for_booking(booking)
    if bill is None:
        return HttpResponseBadRequest('This booking has no bill to pay.')
    if not Payment.objects.filter(bill=bill).exists():
        try:
            with transaction.atomic():
                order = TravelOrder.objects.select_for_update().get(pk=order.pk)
                record_payment(
                    customer=request.user, amount=order.total_amount,
                    method=method_codes[method], service='flight',
                    description=f'Flight booking {booking.booking_reference}',
                    bill=bill, booking=booking,
                )
                order.payment_method = method_codes[method]
                order.save(update_fields=['payment_method'])
                booking.status = Booking.Status.PENDING
                booking.save(update_fields=['status'])
                log_activity(request.user, 'Submitted flight booking payment',
                             booking.booking_reference)
                from airlines.services import _notify_billing_officers
                _notify_billing_officers(
                    booking,
                    f'Payment for flight booking {booking.booking_reference} is '
                    'waiting for your verification.',
                    title='Flight payment awaiting verification',
                    session_wide=True,
                )
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect('airlines:passenger_payment')

    ticket['payment_method'] = method_label
    ticket['payment_status'] = 'Payment submitted'
    ticket['status'] = 'Payment submitted (awaiting verification)'
    ticket['paid_amount'] = float(order.total_amount)
    request.session['airlines_passenger_ticket'] = ticket
    request.session['airlines_payment_confirmed'] = True
    return redirect('airlines:passenger_payment_confirmation')


def complete_passenger_payment(request):
    """Complete a mock payment without storing or forwarding credentials."""
    if request.method != 'POST':
        return HttpResponseBadRequest('Submit the payment form to continue.')
    ticket = request.session.get('airlines_passenger_ticket')
    if not ticket:
        messages.info(request, 'Review your passenger and seat details before payment.')
        return redirect('airlines:passenger_details')
    if ticket.get('payment_status'):
        return redirect('airlines:passenger_payment_confirmation')

    method_labels = {
        'card': 'Credit / Debit Card',
        'credit_card': 'Credit Card',
        'debit_card': 'Debit Card',
        'gcash': 'GCash',
        'maya': 'Maya',
        'bank': 'Online Banking',
        'bank_transfer': 'Bank Transfer',
        'paypal': 'PayPal',
        'otc': 'Over-the-Counter',
        'qr_ph': 'QR Ph',
    }
    method = str(request.POST.get('payment_choice') or '')
    if method not in method_labels:
        return HttpResponseBadRequest('Choose a valid payment method.')
    if request.POST.get('payment_validated') != '1':
        return HttpResponseBadRequest('Complete payment details before continuing.')

    if ticket.get('is_database'):
        return _complete_database_passenger_payment(
            request, ticket, method, method_labels[method])

    # This project simulates payment. Card number, expiry, CVV, and address
    # fields are never named in the form and are never received by this view.
    ticket['payment_method'] = method_labels[method]
    ticket['payment_status'] = 'Simulated payment successful'
    ticket['status'] = 'Booking confirmed (simulation)'
    ticket['paid_amount'] = ticket.get('fare', {}).get('total', 0)
    request.session['airlines_passenger_ticket'] = ticket
    request.session['airlines_payment_confirmed'] = True
    return redirect('airlines:passenger_payment_confirmation')


def passenger_payment_confirmation(request):
    """Show a refresh-safe confirmation for the simulated payment."""
    ticket = request.session.get('airlines_passenger_ticket')
    if not ticket or not ticket.get('payment_status'):
        messages.info(request, 'Complete the simulated payment to view confirmation.')
        return redirect('airlines:passenger_payment')
    return render(request, 'airlines/passenger_payment_confirmation.html',
                  {'ticket': ticket})


def passenger_ticket(request):
    """Display the last session-backed e-ticket for the sample booking flow."""
    ticket = request.session.get('airlines_passenger_ticket')
    if not ticket:
        messages.info(request, 'Confirm your booking details to view the e-ticket.')
        return redirect('airlines:passenger_details')
    from simulation.completion import record_actor_task_event
    from simulation.task_routing import TASK_ASSIGNMENT_SESSION_KEY

    record_actor_task_event(
        request.user, 'PASSENGER_ETICKET_VIEWED',
        task_assignment_id=request.session.get(TASK_ASSIGNMENT_SESSION_KEY),
        booking_reference=ticket.get('booking_reference', ''),
    )
    return render(request, 'airlines/passenger_ticket.html', {'ticket': ticket})


def _passenger_breakdown_param(raw):
    """Normalise the passenger query parameter into a traveller breakdown.

    The results page sends ``adult:2,child:1,infant:0`` so the page opens
    with the same travellers the search used. A bare number is still accepted
    and is read as a number of adults, so older bookmarks keep working.
    """
    raw = (raw or '').strip()
    if not raw:
        return 'adult:1,child:0,infant:0'

    counts = {'adult': 1, 'child': 0, 'infant': 0}
    if raw.isdigit():
        counts['adult'] = max(1, min(pd_sample.MAX_ADULTS, int(raw)))
        return 'adult:{0},child:0,infant:0'.format(counts['adult'])

    parsed = {}
    for chunk in raw.split(','):
        parts = chunk.split(':')
        if len(parts) != 2:
            continue
        key = parts[0].strip()
        if key not in counts:
            continue
        try:
            parsed[key] = int(parts[1])
        except (TypeError, ValueError):
            continue
    if not parsed:
        return 'adult:1,child:0,infant:0'

    counts['adult'] = max(1, min(pd_sample.MAX_ADULTS, parsed.get('adult', 1)))
    counts['child'] = max(0, min(pd_sample.MAX_CHILDREN, parsed.get('child', 0)))
    counts['infant'] = max(0, min(pd_sample.MAX_INFANTS, parsed.get('infant', 0)))
    counts['infant'] = min(counts['infant'], counts['adult'])
    return 'adult:{0},child:{1},infant:{2}'.format(
        counts['adult'], counts['child'], counts['infant']
    )


def _is_international_route(flight):
    """True when a sample route leaves the Philippines.

    Only the sample codes can reach here, so the Philippines airports are
    listed explicitly; anything else counts as international.
    """
    ph_codes = {'MNL', 'CEB', 'DVO', 'ILO', 'KLO', 'PPS', 'MPH', 'CGY',
                'TAC', 'ZAM'}
    return not ({flight.get('origin_code'), flight.get('destination_code')}
                <= ph_codes)


@xframe_options_sameorigin
@login_required
@student_booking_required
def book_flight(request, flight_id):
    flight = get_object_or_404(
        Flight.objects.select_related(
            'airline', 'aircraft',
            'aircraft__aircraft_type__manufacturer',
            'aircraft__seat_layout__aircraft_type__manufacturer',
            'airline__default_aircraft_type__manufacturer',
        ), pk=flight_id)
    # A round trip is booked as one journey, so opening the return leg lands on
    # the outbound leg — that keeps the booking stored departure-first and stops
    # a passenger from buying a return that has no outward flight behind it.
    if flight.is_return_leg and flight.partner_flight is not None:
        return redirect('airlines:book', flight.partner_flight.pk)
    if not resource_is_bookable(flight) or flight.status not in (Flight.Status.SCHEDULED, Flight.Status.DELAYED):
        messages.error(request, "This flight is not currently bookable.")
        return redirect('airlines:list')

    # The return leg is its own flight, so it has its own cabin, capacity and
    # seat map — booking the outbound seat does not reserve a seat inbound.
    return_flight = flight.return_flight
    if return_flight is not None:
        if (not resource_is_bookable(return_flight)
                or return_flight.status not in (Flight.Status.SCHEDULED, Flight.Status.DELAYED)):
            messages.error(request, "The return leg of this trip is not currently bookable.")
            return redirect('airlines:list')

    booked = _booked_seats(flight)
    remaining = max(0, flight.capacity - booked)
    if remaining <= 0:
        messages.error(request, "This flight is fully booked (no seats available).")
        return redirect('airlines:list')
    seat_map = _seat_map(flight)

    return_remaining = None
    return_seat_map = None
    if return_flight is not None:
        return_remaining = max(
            0, return_flight.capacity - _booked_seats(return_flight, TripSegment.RETURN))
        if return_remaining <= 0:
            messages.error(request, "The return leg of this trip is fully booked.")
            return redirect('airlines:list')
        return_seat_map = _seat_map(return_flight, TripSegment.RETURN)

    if return_flight is not None:
        # The operator already scheduled both legs, so the trip type and the
        # return date are facts of the schedule rather than a passenger choice.
        trip_type = Booking.TripType.ROUND_TRIP
        return_date = return_flight.departure_time.date().isoformat()
    else:
        trip_type = (request.POST.get('trip_type') or request.GET.get('trip_type')
                     or flight.trip_type or Booking.TripType.ONE_WAY)
        if trip_type not in (Booking.TripType.ONE_WAY, Booking.TripType.ROUND_TRIP):
            trip_type = Booking.TripType.ONE_WAY
        return_date = (request.POST.get('return_date') or request.GET.get('return_date') or '').strip()
    departure_date = (request.POST.get('departure_date') or request.GET.get('departure_date') or '').strip()
    return_date_obj = _parse_date(return_date)
    try:
        passengers = int(
            request.POST.get('passengers')
            or request.GET.get('passengers')
            or 1
        )
    except (TypeError, ValueError):
        passengers = 1
    selected_fare_class = (
        request.POST.get('fare_class')
        or request.GET.get('fare_class')
        or Flight.FareClass.ECONOMY
    )

    def _trip_context():
        return {
            'trip_type': trip_type,
            'return_date': return_date,
            'departure_date': departure_date,
            'passengers': passengers,
            'fare_class': selected_fare_class,
            'return_flight': return_flight,
            'return_seat_map': return_seat_map,
            'return_remaining': return_remaining,
        }

    def _rerender(**extra):
        return render(request, 'airlines/book.html', {
            'flight': flight,
            'remaining': remaining,
            'seat_map': seat_map,
            **_trip_context(),
            **extra,
        })

    # Flight search and older bookmarks still point at ``/flights/book/<id>/``.
    # Send new page visits into the current passenger information flow, using
    # the selected database flight so its real fares, seat map and policy are
    # shown. Keep POST handling below for already-open legacy booking forms.
    if request.method == 'GET':
        passenger_params = {
            'flight_id': flight.pk,
            'trip_type': trip_type,
            'departure_date': departure_date,
            'return_date': return_date,
            'fare_class': selected_fare_class,
            'passengers': request.GET.get('passengers') or str(passengers),
        }
        tab_context = request.GET.get('ctx')
        if tab_context:
            passenger_params['ctx'] = tab_context
        return redirect(
            f"{reverse('airlines:passenger_details')}?{urlencode(passenger_params)}")

    if request.method == 'POST':
        if trip_type == Booking.TripType.ROUND_TRIP and not return_date_obj:
            messages.error(request, 'Return date is required for a Round-Trip booking.')
            return _rerender()
        if return_flight is None and return_date_obj and return_date_obj <= flight.departure_time.date():
            messages.error(request, 'Return date must be after the departure date.')
            return _rerender()
        try:
            passengers = int(request.POST.get('passengers') or 1)
        except (TypeError, ValueError):
            passengers = 1
        if passengers < 1:
            messages.error(request, 'At least 1 passenger is required.')
            return _rerender()
        if passengers > remaining:
            messages.error(request, f"Only {remaining} seat(s) remain on this flight.")
            return _rerender()
        if return_flight is not None and passengers > return_remaining:
            messages.error(
                request,
                f"Only {return_remaining} seat(s) remain on the return leg.")
            return _rerender()

        passenger_names = request.POST.getlist('passenger_names')
        primary_seat = (request.POST.get('primary_seat') or '').strip().upper()
        seat_numbers = request.POST.getlist('seat_numbers')
        primary_return_seat = (request.POST.get('primary_return_seat') or '').strip().upper()
        return_seat_numbers = request.POST.getlist('return_seat_numbers')
        travel_document_numbers = request.POST.getlist('travel_document_numbers')
        fare_class = (request.POST.get('fare_class') or Flight.FareClass.ECONOMY).strip()
        # Seat 1 (the primary guest) is submitted separately; every other
        # seat comes from the dynamic passenger rows that only render for
        # 2+ seats.
        all_seats = ([primary_seat] + list(seat_numbers))[:passengers]
        all_return_seats = (
            [primary_return_seat] + list(return_seat_numbers))[:passengers] \
            if return_flight is not None else []

        # Real-flight style group booking: one booking contains all passengers.
        # Validate the requested seats before creating anything so a duplicate
        # seat cannot produce a server error or a partial booking.
        selected_seats = [s.strip().upper() for s in all_seats if s.strip()]
        # A seat number the layout does not have is a forged or stale form, so
        # it is rejected before any booking row is written.
        if selected_seats and not _seats_exist(flight, selected_seats):
            messages.error(request, 'One or more selected seats are not on this aircraft.')
            return _rerender()

        if len(selected_seats) != len(set(selected_seats)):
            messages.error(request, 'Each passenger must have a different seat number.')
            return _rerender()
        if selected_seats:
            occupied = set(
                Booking.BookingSeat.objects.filter(
                    booking__flight=flight,
                    segment=TripSegment.DEPARTURE,
                    seat_number__in=selected_seats,
                ).exclude(booking__status__in=_cutoff_statuses())
                .values_list('seat_number', flat=True)
            )
            if occupied:
                messages.error(request, f"Seat(s) already assigned on this flight: {', '.join(sorted(occupied))}.")
                return _rerender()

        # Every passenger on one booking shares the cabin they are seated in, so
        # a fare class the aircraft does not fly cannot be charged for.
        if fare_class not in flight.cabin_classes:
            messages.error(request, 'This flight does not offer that cabin.')
            return _rerender()

        # ---- Return leg -------------------------------------------------
        # A round trip is validated on its own leg: the seats are checked
        # against the return aircraft's layout, not the departure one, and the
        # same seat number is free to be reused inbound.
        if return_flight is not None:
            selected_return_seats = [s.strip().upper() for s in all_return_seats if s.strip()]
            if len(selected_return_seats) != passengers:
                messages.error(
                    request,
                    f"Choose a return seat for each of the {passengers} passenger(s).")
                return _rerender()
            if not _seats_exist(return_flight, selected_return_seats):
                messages.error(
                    request, 'One or more return seats are not on the return aircraft.')
                return _rerender()
            if len(selected_return_seats) != len(set(selected_return_seats)):
                messages.error(request, 'Each passenger must have a different return seat.')
                return _rerender()
            occupied_return = set(
                Booking.BookingSeat.objects.filter(
                    booking__return_flight=return_flight,
                    segment=TripSegment.RETURN,
                    seat_number__in=selected_return_seats,
                ).exclude(booking__status__in=_cutoff_statuses())
                .values_list('seat_number', flat=True)
            )
            if occupied_return:
                messages.error(
                    request,
                    f"Return seat(s) already assigned: {', '.join(sorted(occupied_return))}.")
                return _rerender()
            if fare_class not in return_flight.cabin_classes:
                messages.error(
                    request,
                    "The return flight does not offer that cabin — pick a cabin "
                    "both flights operate.")
                return _rerender()
        else:
            selected_return_seats = []

        seat_quotes = {}
        seat_charge = Decimal('0.00')
        for seat_flight, numbers in ((flight, selected_seats),
                                     (return_flight, selected_return_seats)):
            if not numbers:
                continue
            resolved, seat_error = _seat_selection(seat_flight, numbers, fare_class)
            if seat_error:
                messages.error(request, seat_error)
                return _rerender()
            for number, quote in resolved.items():
                seat_quotes[(seat_flight.pk, number)] = quote
                seat_charge += Decimal(quote['price'] or 0)

        # Passenger 1 is always the primary guest (account owner); the form
        # only submits names for the additional seats, so the lead name is
        # fixed to the account.
        lead_name = request.user.get_full_name() or request.user.username or 'Passenger'
        names = [lead_name]
        for n in passenger_names[:passengers - 1]:
            names.append(n)
        while len(names) < passengers:
            names.append('')

        extras = Service.objects.none()
        try:
            baggage_kg = Decimal(request.POST.get('baggage') or '0')
        except (InvalidOperation, TypeError, ValueError):
            baggage_kg = Decimal('0')
        baggage_kg = max(Decimal('0'), baggage_kg)
        baggage_charge = baggage_charge_for_kg(
            flight.baggage_rate, baggage_kg)
        fare = flight.fare_for(fare_class)
        return_fare = (return_flight.fare_for(fare_class)
                       if return_flight is not None else None)
        items = compute_airline_bill(flight, passengers, fare, services=extras,
                                     baggage_charge=baggage_charge, baggage_kg=baggage_kg,
                                     return_flight=return_flight, return_fare=return_fare)
        for seat_number in sorted(set(selected_seats) | set(selected_return_seats)):
            line_charge = Decimal('0.00')
            labels = []
            for seat_flight in (flight, return_flight):
                if seat_flight is None:
                    continue
                quote = seat_quotes.get((seat_flight.pk, seat_number))
                if quote is None:
                    continue
                line_charge += Decimal(quote['price'] or 0)
                labels.append(f"{seat_flight.flight_number} {quote['label']}")
            if line_charge:
                items.append({
                    'label': f"Seat {seat_number} ({labels[0] if labels else 'Seat selection'})",
                    'description': ' · '.join(labels),
                    'quantity': 1, 'rate': line_charge, 'amount': line_charge,
                })
        total = bill_items_total(items)

        booking = Booking.objects.create(
            flight=flight,
            return_flight=return_flight,
            passenger=request.user,
            status=Booking.Status.PENDING,
            trip_type=trip_type,
            return_date=return_date_obj if trip_type == Booking.TripType.ROUND_TRIP else None,
            extra_baggage=baggage_charge,
            extra_baggage_kg=baggage_kg,
            seat_selection=seat_charge,
            travel_document_type='PASSPORT',
            travel_document_number=request.POST.get('travel_document_number', ''),
            payer_name=request.POST.get('payer_name', request.user.get_full_name() or request.user.username),
            payer_contact=request.POST.get('payer_contact', request.user.contact_number or ''),
            special_requests=request.POST.get('special_requests', ''),
        )
        # The primary guest's travel document is the booking-level one; each
        # additional passenger submits its own from the dynamic rows.
        booking_doc_type = 'PASSPORT'
        booking_doc_number = request.POST.get('travel_document_number', '')
        for i in range(passengers):
            if i == 0:
                seat_doc_type = booking_doc_type
                seat_doc_number = booking_doc_number
            else:
                seat_doc_type = 'PASSPORT'
                seat_doc_number = travel_document_numbers[i - 1] if i - 1 < len(travel_document_numbers) else ''
            outbound_seat = all_seats[i] if i < len(all_seats) else ''
            outbound_quote = seat_quotes.get((flight.pk, outbound_seat), {})
            Booking.BookingSeat.objects.create(
                booking=booking,
                passenger_name=names[i] if i < len(names) else '',
                seat_number=outbound_seat,
                segment=TripSegment.DEPARTURE,
                fare_class=fare_class,
                seat_type=outbound_quote.get('code', ''),
                seat_type_label=outbound_quote.get('label', ''),
                seat_price=outbound_quote.get('price', 0),
                travel_document_type=seat_doc_type,
                travel_document_number=seat_doc_number,
            )
            # The return leg is a second seat for the same traveler, on the
            # return aircraft — 12A out, 14C back.
            if return_flight is not None and i < len(all_return_seats):
                return_seat = all_return_seats[i]
                return_quote = seat_quotes.get((return_flight.pk, return_seat), {})
                Booking.BookingSeat.objects.create(
                    booking=booking,
                    passenger_name=names[i] if i < len(names) else '',
                    seat_number=return_seat,
                    segment=TripSegment.RETURN,
                    fare_class=fare_class,
                    seat_type=return_quote.get('code', ''),
                    seat_type_label=return_quote.get('label', ''),
                    seat_price=return_quote.get('price', 0),
                    travel_document_type=seat_doc_type,
                    travel_document_number=seat_doc_number,
                )
        booking.services.set(extras)
        bill = create_bill(service='flight', customer=request.user, items=items, booking=booking)
        booking.total_bill = total
        booking.save(update_fields=['total_bill'])

        from simulation.completion import complete_guest_booking
        from simulation.task_routing import TASK_ASSIGNMENT_SESSION_KEY

        complete_guest_booking(
            request.user,
            task_assignment_id=request.session.get(TASK_ASSIGNMENT_SESSION_KEY),
            booking_reference=booking.booking_reference,
        )
        from simulation.completion import record_actor_task_event
        record_actor_task_event(
            request.user, 'PASSENGER_SEAT_SELECTED',
            task_assignment_id=request.session.get(TASK_ASSIGNMENT_SESSION_KEY),
            booking_reference=booking.booking_reference,
        )

        if request.POST.get('book_and_add') == '1':
            try:
                add_establishment_booking(request, booking)
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect('airlines:booking_detail', booking.id)
            messages.success(request, f'Added to this establishment booking: {booking.booking_reference}')
            return redirect('transactions:establishment_booking')

        if request.POST.get('add_to_cart') == '1':


            add_booking_to_cart(request, booking)


            messages.success(request, f"Added to your Trip Cart: {booking.booking_reference}")


            return redirect('transactions:cart')



        passenger_count = passengers
        passenger_summary = f"{passenger_count} passenger" if passenger_count == 1 else f"{passenger_count} passengers"
        if return_flight is not None:
            route_summary = (
                f"{flight.flight_number} {flight.origin} → {flight.destination} ⇄ "
                f"{return_flight.flight_number} {return_flight.origin} → {return_flight.destination}")
        else:
            route_summary = f"{flight.flight_number} {flight.origin} → {flight.destination}"
        order = create_single_booking_order(
            request=request,
            booking=booking,
            service='flight',
            amount=total,
            payment_method=request.POST.get('payment_method', 'GCASH'),
            description=(f"{route_summary} · {passenger_summary}"),
            items=items,
            pay_later=request.POST.get('pay_later') == 'on',
        )
        booking.refresh_from_db()
        if request.POST.get('pay_later') == 'on':
            messages.success(request, f"Flight order created: {order.order_reference} · {passenger_summary} under ONE transaction (pending payment).")
        else:
            messages.success(request, f"Flight booked successfully: {order.order_reference} · {passenger_summary} under ONE transaction.")
        return redirect('transactions:order_detail', order.id)

    return _rerender()


@login_required
@student_booking_required
def book_itinerary(request, itinerary_id):
    """Book a whole connecting journey as one reservation.

    The passenger picks a seat on *every* leg, because each leg is a different
    airframe with a different cabin: 12A on the MNL-SIN aircraft is not the seat
    they will sit in on SIN-DXB.  All legs are written to one ``Booking`` with
    ``Booking.itinerary`` set, so the ticket, the booking detail page and the
    billing all show the journey as the single thing it is.

    Capacity is checked on the tightest leg rather than summed, since one
    passenger occupies one seat on every leg.
    """
    itinerary = get_object_or_404(
        FlightItinerary.objects.select_related('airline'), pk=itinerary_id)
    legs = list(itinerary.ordered_legs)
    if not resource_is_bookable(itinerary) or not itinerary.is_bookable():
        messages.error(request, "This itinerary is not currently bookable.")
        return redirect('airlines:itinerary_public_detail', itinerary.pk)

    segment_rows = []
    for index, leg in enumerate(legs):
        leg_booked = _booked_seats(leg)
        segment_rows.append({
            'index': index,
            'flight': leg,
            'seat_map': _seat_map(leg),
            'remaining': max(0, leg.capacity - leg_booked),
        })
    if not segment_rows:
        messages.error(request, "This itinerary has no flight segments to book.")
        return redirect('airlines:itinerary_public_detail', itinerary.pk)

    # The tightest leg sets the party size: three free seats on the last hop
    # cannot carry four passengers through the first.
    remaining = min(row['remaining'] for row in segment_rows)
    if remaining <= 0:
        full = next(row for row in segment_rows if row['remaining'] <= 0)
        messages.error(
            request,
            f"Segment {full['flight'].segment_order} "
            f"({full['flight'].flight_number}) is fully booked.")
        return redirect('airlines:itinerary_public_detail', itinerary.pk)
    timing = itinerary.timing
    try:
        passengers = int(
            request.POST.get('passengers')
            or request.GET.get('passengers')
            or 1
        )
    except (TypeError, ValueError):
        passengers = 1
    available_fare_classes = [
        fare_class for fare_class in legs[0].cabin_classes
        if all(fare_class in leg.cabin_classes for leg in legs[1:])
    ]
    selected_fare_class = (
        request.POST.get('fare_class')
        or request.GET.get('fare_class')
        or Flight.FareClass.ECONOMY
    )

    def _rerender(**extra):
        return render(request, 'airlines/book_itinerary.html', {
            'itinerary': itinerary,
            'timing': timing,
            'legs': legs,
            'segment_rows': segment_rows,
            'remaining': remaining,
            'trip_type': itinerary.trip_type,
            'passengers': passengers,
            'fare_class': selected_fare_class,
            'available_fare_classes': available_fare_classes,
            **extra,
        })

    if request.method == 'POST':
        # ---- Seats, validated per leg ------------------------------------
        # The seat lists themselves fix the party size: each leg's field carries
        # the whole party, one entry per passenger. Reading the count off the
        # seats rather than trusting a posted number is what stops a forged
        # "passengers=1" from selling a seat list nobody paid for.
        seats_by_leg = {}
        for row in segment_rows:
            leg = row['flight']
            order = leg.segment_order
            chosen = _posted_seat_list(request, row['index'])
            if not chosen:
                messages.error(
                    request,
                    f"Choose a seat for every passenger on segment {order} "
                    f"({leg.flight_number}).")
                return _rerender()
            if len(chosen) != len(set(chosen)):
                messages.error(
                    request,
                    f"Each passenger must have a different seat on segment "
                    f"{order} ({leg.flight_number}).")
                return _rerender()
            if not _seats_exist(leg, chosen):
                messages.error(
                    request,
                    f"One or more selected seats are not on the aircraft "
                    f"operating segment {order} ({leg.flight_number}).")
                return _rerender()
            occupied = set(
                Booking.BookingSeat.objects.filter(
                    flight=leg,
                    seat_number__in=chosen,
                ).exclude(booking__status__in=_cutoff_statuses())
                .values_list('seat_number', flat=True))
            if occupied:
                messages.error(
                    request,
                    f"Seat(s) already assigned on segment {order} "
                    f"({leg.flight_number}): {', '.join(sorted(occupied))}.")
                return _rerender()
            seats_by_leg[leg.pk] = chosen

        # One passenger occupies one seat on every leg, so a leg that carries a
        # different number of seats from the rest is a tampered or half-filled
        # form: it would leave someone unbumped at a connection.
        party_sizes = {len(seats) for seats in seats_by_leg.values()}
        if len(party_sizes) != 1:
            messages.error(
                request,
                "Every segment of this itinerary needs a seat for each "
                "passenger, so all segments must have the same number of seats "
                "chosen.")
            return _rerender()
        passengers = party_sizes.pop()

        claimed = request.POST.get('passengers')
        if claimed not in (None, ''):
            try:
                claimed = int(claimed)
            except (TypeError, ValueError):
                claimed = 0
            if claimed != passengers:
                messages.error(
                    request,
                    f"You chose {passengers} seat(s) per segment but asked for "
                    f"{claimed} passenger(s). Choose one seat per passenger on "
                    "every segment.")
                return _rerender()

        if passengers > remaining:
            messages.error(
                request,
                f"Only {remaining} seat(s) remain on this itinerary's tightest leg.")
            return _rerender()

        # One cabin for the whole journey: a fare class the tightest leg's
        # aircraft does not fly cannot be charged for.
        fare_class = (request.POST.get('fare_class')
                      or Flight.FareClass.ECONOMY).strip()
        for leg in legs:
            if fare_class not in leg.cabin_classes:
                messages.error(
                    request,
                    f"Segment {leg.segment_order} ({leg.flight_number}) does not "
                    f"offer {fare_class}; pick a cabin every segment operates.")
                return _rerender()

        seat_quotes = {}
        seat_charge = Decimal('0.00')
        for leg in legs:
            resolved, seat_error = _seat_selection(
                leg, seats_by_leg[leg.pk], fare_class)
            if seat_error:
                messages.error(
                    request,
                    f"Segment {leg.segment_order} ({leg.flight_number}): {seat_error}")
                return _rerender()
            for number, quote in resolved.items():
                seat_quotes[(leg.pk, number)] = quote
                seat_charge += Decimal(quote['price'] or 0)

        lead_name = request.user.get_full_name() or request.user.username or 'Passenger'
        names = [lead_name]
        for name in request.POST.getlist('passenger_names')[:passengers - 1]:
            names.append(name)
        while len(names) < passengers:
            names.append('')

        extras = Service.objects.none()
        try:
            baggage_kg = Decimal(request.POST.get('baggage') or '0')
        except (InvalidOperation, TypeError, ValueError):
            baggage_kg = Decimal('0')
        baggage_kg = max(Decimal('0'), baggage_kg)
        # The rate is the itinerary's, falling back to the first leg's, so the
        # quoted price matches what the journey card showed.
        baggage_rate = itinerary.baggage_rate or legs[0].baggage_rate or 0
        baggage_charge = baggage_charge_for_kg(baggage_rate, baggage_kg)

        # Each leg keeps its own fare; the chain sums to the journey price.
        leg_fares = [(leg, leg.fare_for(fare_class)) for leg in legs]
        items = compute_airline_bill(
            legs[0], passengers, leg_fares[0][1], services=extras,
            baggage_charge=baggage_charge, baggage_kg=baggage_kg,
            itinerary_legs=leg_fares)
        for i in range(passengers):
            line_charge = Decimal('0.00')
            labels = []
            for leg in legs:
                quote = seat_quotes.get((leg.pk, seats_by_leg[leg.pk][i]))
                if quote is None:
                    continue
                line_charge += Decimal(quote['price'] or 0)
                labels.append(f"{leg.flight_number} {quote['label']}")
            if line_charge:
                items.append({
                    'label': f"Seat {seats_by_leg[legs[0].pk][i]} "
                             f"({labels[0] if labels else 'Seat selection'})",
                    'description': ' · '.join(labels),
                    'quantity': 1, 'rate': line_charge, 'amount': line_charge,
                })
        total = bill_items_total(items)

        travel_document_type = 'PASSPORT'
        travel_document_number = request.POST.get('travel_document_number', '')
        extra_doc_numbers = request.POST.getlist('travel_document_numbers')

        with transaction.atomic():
            booking = Booking.objects.create(
                itinerary=itinerary,
                flight=legs[0],
                passenger=request.user,
                status=Booking.Status.PENDING,
                trip_type=Booking.TripType.ONE_WAY,
                extra_baggage=baggage_charge,
                extra_baggage_kg=baggage_kg,
                seat_selection=seat_charge,
                travel_document_type=travel_document_type,
                travel_document_number=travel_document_number,
                payer_name=request.POST.get(
                    'payer_name',
                    request.user.get_full_name() or request.user.username),
                payer_contact=request.POST.get(
                    'payer_contact', request.user.contact_number or ''),
                special_requests=request.POST.get('special_requests', ''),
            )
            for leg in legs:
                for i in range(passengers):
                    if i == 0:
                        seat_doc_type = travel_document_type
                        seat_doc_number = travel_document_number
                    else:
                        seat_doc_type = 'PASSPORT'
                        seat_doc_number = (extra_doc_numbers[i - 1]
                                           if i - 1 < len(extra_doc_numbers) else '')
                    seat_number = seats_by_leg[leg.pk][i]
                    quote = seat_quotes.get((leg.pk, seat_number), {})
                    Booking.BookingSeat.objects.create(
                        booking=booking,
                        flight=leg,
                        segment_order=leg.segment_order,
                        passenger_name=names[i] if i < len(names) else '',
                        seat_number=seat_number,
                        segment=TripSegment.DEPARTURE,
                        fare_class=fare_class,
                        seat_type=quote.get('code', ''),
                        seat_type_label=quote.get('label', ''),
                        seat_price=quote.get('price', 0),
                        travel_document_type=seat_doc_type,
                        travel_document_number=seat_doc_number,
                    )
            booking.services.set(extras)
            bill = create_bill(service='flight', customer=request.user, items=items,
                               booking=booking)
            booking.total_bill = total
            booking.save(update_fields=['total_bill'])

        from simulation.completion import complete_guest_booking
        from simulation.task_routing import TASK_ASSIGNMENT_SESSION_KEY

        complete_guest_booking(
            request.user,
            task_assignment_id=request.session.get(TASK_ASSIGNMENT_SESSION_KEY),
            booking_reference=booking.booking_reference,
        )
        from simulation.completion import record_actor_task_event
        record_actor_task_event(
            request.user, 'PASSENGER_SEAT_SELECTED',
            task_assignment_id=request.session.get(TASK_ASSIGNMENT_SESSION_KEY),
            booking_reference=booking.booking_reference,
        )

        if request.POST.get('book_and_add') == '1':
            try:
                add_establishment_booking(request, booking)
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect('airlines:booking_detail', booking.id)
            messages.success(
                request,
                f'Added to this establishment booking: {booking.booking_reference}')
            return redirect('transactions:establishment_booking')

        if request.POST.get('add_to_cart') == '1':
            add_booking_to_cart(request, booking)
            messages.success(
                request, f"Added to your Trip Cart: {booking.booking_reference}")
            return redirect('transactions:cart')

        passenger_summary = (f"{passengers} passenger" if passengers == 1
                             else f"{passengers} passengers")
        route_summary = (f"{itinerary.itinerary_reference} {itinerary.route_label} "
                         f"({itinerary.stops_label})")
        order = create_single_booking_order(
            request=request,
            booking=booking,
            service='flight',
            amount=total,
            payment_method=request.POST.get('payment_method', 'GCASH'),
            description=f"{route_summary} · {passenger_summary}",
            items=items,
            pay_later=request.POST.get('pay_later') == 'on',
        )
        booking.refresh_from_db()
        if request.POST.get('pay_later') == 'on':
            messages.success(
                request,
                f"Flight order created: {order.order_reference} · {route_summary} "
                f"· {passenger_summary} under ONE transaction (pending payment).")
        else:
            messages.success(
                request,
                f"Flight booked successfully: {order.order_reference} · "
                f"{route_summary} · {passenger_summary} under ONE transaction.")
        return redirect('transactions:order_detail', order.id)

    return _rerender()


@manager_required
def bookings(request):
    from django.contrib.contenttypes.models import ContentType
    from transactions.models import Bill

    booking_type = ContentType.objects.get_for_model(Booking)
    bill_total = (Bill.objects.filter(
        content_type=booking_type, object_id=OuterRef('pk'),
    ).order_by('-created_at').values('total_amount')[:1])
    qs = Booking.objects.select_related('passenger', 'flight__airline')
    qs = qs.annotate(display_total_bill=Coalesce(
        Subquery(bill_total), F('total_bill')))
    airline_ids = _assigned_airline_ids_for_management(request)
    if airline_ids is not None:
        active_assignment = getattr(request, 'active_simulation_assignment', None)
        verified_session_references = _session_payment_verified_references(
            active_assignment)
        session_bookings = Q(booking_reference__in=verified_session_references)
        if (active_assignment
                and active_assignment.role in {
                    'AIRLINE_FRONT_DESK', 'AIRLINE_TICKETING_OFFICER'}):
            verified_session_references = _session_front_desk_booking_references(
                active_assignment, verified_session_references)
            verified_session_references = set(verified_session_references).union(
                _front_desk_billing_verified_booking_references(active_assignment))
            session_bookings = Q(booking_reference__in=verified_session_references)
            session_bookings &= Q(status__in=(
                Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN,
                Booking.Status.CHECKED_OUT))
        qs = qs.filter(
            Q(flight__airline_id__in=airline_ids)
            | session_bookings
        )
    q = request.GET.get('q', '')
    status = request.GET.get('status', '')
    trip_type = request.GET.get('trip_type', '')
    flight_id = request.GET.get('flight', '')
    date_from = request.GET.get('date_from', '')
    date_to = request.GET.get('date_to', '')
    if q:
        qs = qs.filter(
            Q(booking_reference__icontains=q) |
            Q(passenger__username__icontains=q) |
            Q(passenger__first_name__icontains=q) |
            Q(passenger__last_name__icontains=q) |
            Q(flight__flight_number__icontains=q)
        )
    if status:
        qs = qs.filter(status=status)
    if trip_type:
        qs = qs.filter(trip_type=trip_type)
    if flight_id:
        qs = qs.filter(flight_id=flight_id)
    if date_from:
        from_dt = _parse_dt(date_from)
        if from_dt:
            qs = qs.filter(created_at__date__gte=from_dt.date())
    if date_to:
        to_dt = _parse_dt(date_to)
        if to_dt:
            qs = qs.filter(created_at__date__lte=to_dt.date())
    flights = Flight.objects.all()
    if airline_ids is not None:
        flights = flights.filter(airline_id__in=airline_ids)
    page_query = request.GET.copy()
    page_query.pop('page', None)
    bookings_page = Paginator(qs, 15).get_page(request.GET.get('page'))
    return render(request, 'airlines/bookings.html', {
        'bookings': bookings_page,
        'bookings_page': bookings_page,
        'page_query': page_query.urlencode(),
        'flights': flights,
        'q': q, 'status': status, 'trip_type': trip_type, 'flight': flight_id,
        'date_from': date_from, 'date_to': date_to,
        'trip_type_choices': Booking.TripType.choices,
    })


def _assigned_airline_ids(user):
    from django.contrib.contenttypes.models import ContentType
    from simulation.models import SimulationRoleAssignment

    airline_type = ContentType.objects.get_for_model(Airline)
    return SimulationRoleAssignment.objects.filter(
        student=user,
        role__in=(
            SimulationRoleAssignment.Role.AIRLINE_RESERVATION_AGENT,
            SimulationRoleAssignment.Role.AIRLINE_FRONT_DESK,
            'AIRLINE_TICKETING_OFFICER',
        ),
        status=SimulationRoleAssignment.AssignmentStatus.ACTIVE,
        establishment__entity_type=airline_type,
    ).values_list('establishment__entity_id', flat=True)


def _session_payment_verified_references(assignment):
    if (assignment is None
            or assignment.role not in {
                'AIRLINE_RESERVATION_AGENT', 'AIRLINE_FRONT_DESK',
                'AIRLINE_TICKETING_OFFICER',
            }):
        return []
    from simulation.models import SimulationAssignmentTaskCompletion

    return SimulationAssignmentTaskCompletion.objects.filter(
        _airline_assignment_scope(assignment, prefix='assignment__'),
        assignment__role='PASSENGER_AIRLINE',
        completion_event='PAYMENT_VERIFIED',
    ).exclude(booking_reference='').values_list('booking_reference', flat=True)


def _airline_assignment_scope(assignment, *, prefix=''):
    activity_scope = Q(**{f'{prefix}activity_name': assignment.activity_name})
    if assignment.assigned_by_id:
        activity_scope &= Q(**{f'{prefix}assigned_by_id': assignment.assigned_by_id})
    if assignment.session_id is not None:
        return Q(**{f'{prefix}session_id': assignment.session_id}) | activity_scope
    return activity_scope


def _session_front_desk_booking_references(assignment, payment_references=()):
    """Find verified airline bookings confirmed by this session's Reservation Officer."""
    if assignment is None:
        return payment_references
    from django.contrib.contenttypes.models import ContentType
    from simulation.models import SimulationRoleAssignment
    from transactions.models import Bill

    reservation_officer_ids = SimulationRoleAssignment.objects.filter(
        _airline_assignment_scope(assignment),
        role='AIRLINE_RESERVATION_AGENT',
        status__in=(SimulationRoleAssignment.AssignmentStatus.ACTIVE,
                    SimulationRoleAssignment.AssignmentStatus.DONE),
    ).values_list('student_id', flat=True)
    booking_type = ContentType.objects.get_for_model(Booking)
    fully_verified_bill_ids = Bill.objects.filter(
        content_type=booking_type,
        status=Bill.Status.FULLY_PAID,
        verified_at__isnull=False,
    ).values_list('object_id', flat=True)
    from simulation.models import SimulationAssignmentTaskCompletion
    passenger_selected_references = SimulationAssignmentTaskCompletion.objects.filter(
        _airline_assignment_scope(assignment, prefix='assignment__'),
        assignment__role='PASSENGER_AIRLINE',
        completion_event='CUSTOMER_BOOKING_SUBMITTED',
    ).exclude(booking_reference='').values_list('booking_reference', flat=True)
    passenger_assignments = SimulationRoleAssignment.objects.filter(
        _airline_assignment_scope(assignment),
        student_id=OuterRef('passenger_id'),
        role='PASSENGER_AIRLINE',
        status__in=(SimulationRoleAssignment.AssignmentStatus.ACTIVE,
                    SimulationRoleAssignment.AssignmentStatus.DONE),
        assigned_at__lte=OuterRef('created_at'),
    )
    session_passenger_booking_ids = Booking.objects.filter(
        pk__in=fully_verified_bill_ids,
        status__in=(Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN,
                    Booking.Status.CHECKED_OUT),
    ).annotate(
        passenger_has_session_assignment=Exists(passenger_assignments),
    ).filter(passenger_has_session_assignment=True).values('pk')
    session_passenger_bookings = Booking.objects.filter(
        pk__in=session_passenger_booking_ids,
    ).exclude(booking_reference='').values_list('booking_reference', flat=True)
    confirmed_references = Booking.objects.filter(
        Q(confirmed_by_id__in=reservation_officer_ids)
        | Q(booking_reference__in=passenger_selected_references)
        | Q(pk__in=session_passenger_booking_ids),
        pk__in=fully_verified_bill_ids,
        status__in=(Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN,
                    Booking.Status.CHECKED_OUT),
    ).exclude(booking_reference='').values_list('booking_reference', flat=True)
    return set(payment_references).union(
        confirmed_references, session_passenger_bookings)


def _front_desk_billing_verified_booking_references(assignment):
    """Return paid airline bookings verified by this establishment's Billing Officer."""
    if assignment is None or assignment.establishment_id is None:
        return []
    from django.contrib.contenttypes.models import ContentType
    from simulation.models import SimulationRoleAssignment
    from transactions.models import Bill

    billing_officer_ids = SimulationRoleAssignment.objects.filter(
        role='AIRLINE_BILLING_OFFICER',
        status__in=(SimulationRoleAssignment.AssignmentStatus.ACTIVE,
                    SimulationRoleAssignment.AssignmentStatus.DONE),
        establishment_id=assignment.establishment_id,
    ).values_list('student_id', flat=True)
    if not billing_officer_ids.exists():
        return []
    booking_type = ContentType.objects.get_for_model(Booking)
    fully_verified_bill_ids = Bill.objects.filter(
        content_type=booking_type,
        status=Bill.Status.FULLY_PAID,
        verified_at__isnull=False,
        verified_by_id__in=billing_officer_ids,
    ).values_list('object_id', flat=True)
    return Booking.objects.filter(
        pk__in=fully_verified_bill_ids,
        status__in=(Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN,
                    Booking.Status.CHECKED_OUT),
    ).exclude(booking_reference='').values_list('booking_reference', flat=True)


def _airline_assignment_can_access_booking(
        user, booking, session_id=None, *, allowed_statuses=None,
        front_desk_assignment=None):
    from establishments.models import establishment_for_instance

    establishment = establishment_for_instance(booking.flight.airline)
    if establishment and establishment.entity_id in set(_assigned_airline_ids(user)):
        return True
    if (not session_id or not getattr(booking, 'booking_reference', '')
            or (allowed_statuses and booking.status not in allowed_statuses)):
        return False
    from simulation.models import SimulationAssignmentTaskCompletion

    if SimulationAssignmentTaskCompletion.objects.filter(
        assignment__role='PASSENGER_AIRLINE',
        assignment__session_id=session_id,
        completion_event='PAYMENT_VERIFIED',
        booking_reference=booking.booking_reference,
    ).exists():
        return True
    if front_desk_assignment is not None:
        allowed_references = set(_session_front_desk_booking_references(
            front_desk_assignment,
            _session_payment_verified_references(front_desk_assignment)))
        allowed_references.update(
            _front_desk_billing_verified_booking_references(front_desk_assignment))
        return booking.booking_reference in allowed_references
    return False


@xframe_options_sameorigin
@login_required
def booking_detail(request, booking_id):
    from accounts.roles import (
        AIRLINE_TICKETING_ROLE_KEYS, can_access_module, can_manage_booking,
        effective_role_keys,
    )
    from transactions.models import Bill, Payment

    from .services import (
        CANCELABLE_STATUSES, cancellation_quote, latest_cancellation_request,
        request_cancellation_refund,
    )

    booking = get_object_or_404(Booking.objects.select_related('passenger', 'flight__airline'), pk=booking_id)
    role_keys = effective_role_keys(request.user)
    active_assignment = getattr(request, 'active_simulation_assignment', None)
    active_role = active_assignment.role if active_assignment else None
    can_manage = bool(can_manage_booking(request.user, 'airlines'))
    reservation_agent_restricted = (
        can_manage
        and 'AIRLINE_RESERVATION_AGENT' in role_keys
        and not can_access_module(request.user, 'airlines')
    )
    if reservation_agent_restricted:
        can_manage = _airline_assignment_can_access_booking(
            request.user, booking,
            getattr(getattr(request, 'active_simulation_assignment', None),
                    'session_id', None))
    front_desk_restricted = (
        can_manage
        and 'AIRLINE_FRONT_DESK' in role_keys
        and (active_role == 'AIRLINE_FRONT_DESK'
             or not can_access_module(request.user, 'airlines'))
    )
    if front_desk_restricted:
        can_manage = _airline_assignment_can_access_booking(
            request.user, booking,
            getattr(getattr(request, 'active_simulation_assignment', None),
                    'session_id', None),
            allowed_statuses=(
                Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN,
                Booking.Status.CHECKED_OUT),
            front_desk_assignment=active_assignment)
    if booking.passenger_id != request.user.id and not can_manage:
        messages.warning(request, "You cannot view this booking.")
        return redirect('airlines:list')

    bill = bill_for_booking(booking)
    payments = bill.payments.all() if bill else Payment.objects.none()
    cancellation = cancellation_quote(booking)
    latest_cancellation = latest_cancellation_request(booking)
    pending_cancellation = (
        latest_cancellation
        if latest_cancellation is not None
        and latest_cancellation.status == 'REQUESTED'
        else None
    )
    can_request_cancellation = (
        booking.status in CANCELABLE_STATUSES
        and (can_manage or booking.passenger_id == request.user.id)
        and not (reservation_agent_restricted and can_manage)
        and not (front_desk_restricted and can_manage)
        and pending_cancellation is None
    )
    ticketing_restricted = (
        can_manage
        and bool(role_keys & AIRLINE_TICKETING_ROLE_KEYS)
        and (active_role in {'AIRLINE_FRONT_DESK', 'AIRLINE_TICKETING_OFFICER'}
             or not can_access_module(request.user, 'airlines'))
    )
    # Passenger check-in and travel completion belong only to Airline Front Desk.
    can_mark_travelled = (
        can_manage and active_role == 'AIRLINE_FRONT_DESK'
        if active_role == 'AIRLINE_FRONT_DESK'
        else can_manage
        and 'AIRLINE_FRONT_DESK' in role_keys
        and not can_access_module(request.user, 'airlines')
    )
    can_print_ticket = _can_print_airline_ticket(request.user, booking)

    if (request.method == 'POST'
            and request.POST.get('action') == 'cancel'
            and booking.passenger_id == request.user.id
            and not can_manage):
        from .services import AirlineWorkflowError

        proof = request.FILES.get('proof')
        proof_type = request.POST.get('proof_type', '')
        if proof is None:
            messages.error(
                request,
                'Upload proof that you own this booking, such as a valid ID or your e-ticket.')
            return redirect('airlines:booking_detail', booking.id)
        if not proof_type:
            messages.error(request, 'Select the type of proof you are uploading.')
            return redirect('airlines:booking_detail', booking.id)
        try:
            request_cancellation_refund(
                booking, request.user,
                reason=request.POST.get('manager_remarks', ''),
                proof=proof, proof_type=proof_type)
        except AirlineWorkflowError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(
                request,
                'Cancellation request submitted. The Airline Billing Officer will review it.')
        return redirect('airlines:booking_detail', booking.id)

    if request.method == 'POST' and can_manage:
        action = request.POST.get('action')
        if can_mark_travelled and action not in {'checkin', 'checkout'}:
            raise PermissionDenied('Airline Front Desk may only process passenger travel operations.')
        if reservation_agent_restricted and (
            action != 'confirm'
            or booking.passenger_id == request.user.id
        ):
            raise PermissionDenied(
                'Airline Reservation Agents may only confirm payment-verified bookings for their assigned airline.')
        if action in {'checkin', 'checkout'} and not can_mark_travelled:
            raise PermissionDenied('Only Airline Front Desk staff may check passengers in or complete travel.')
        if action == 'confirm' and not reservation_agent_restricted:
            raise PermissionDenied('Only the Airline Reservation Officer may confirm a payment-verified booking.')
        if ticketing_restricted:
            allowed_actions = {'modify', 'cancel'}
            if can_mark_travelled:
                allowed_actions.update({'checkin', 'checkout'})
            if action not in allowed_actions:
                raise PermissionDenied(
                    'Airline Ticketing Officers may only process ticket changes, cancellations, and Front Desk travel completion.')
        remark = request.POST.get('manager_remarks', '').strip()
        if action == 'confirm':
            was_pending = booking.status == Booking.Status.PENDING
            confirm_booking(
                booking, request.user,
                task_assignment_id=(
                    getattr(getattr(request, 'active_simulation_assignment', None), 'pk', None)
                    or request.session.get('active_simulation_task_assignment')))
            payment_review_pending = getattr(booking, 'payment_review_pending', False)
            if payment_review_pending:
                messages.warning(request, 'Waiting for the Billing Officer to verify full payment before confirmation.')
            elif remark:
                booking.manager_remarks = remark
                booking.save(update_fields=['manager_remarks'])
            if not payment_review_pending:
                log_activity(booking.passenger, f"Flight {booking.booking_reference} confirmed",
                             f"{booking.flight.flight_number} {booking.flight.origin}-{booking.flight.destination}"
                             + (f" | Remarks: {remark}" if remark else ""))
            if was_pending and not payment_review_pending:
                # Booking creation already queues this notification centrally.
                # The shared outbox makes retries idempotent across modules.
                from notifications.email_service import queue_booking_confirmation
                queue_booking_confirmation(booking)
        elif action == 'decline':
            decline_booking(booking, request.user)
            if remark:
                booking.manager_remarks = remark
                booking.save(update_fields=['manager_remarks'])
            log_activity(booking.passenger, f"Flight {booking.booking_reference} declined",
                         f"{booking.flight.flight_number}"
                         + (f" | Remarks: {remark}" if remark else ""))
        elif action == 'checkin':
            if booking.status != Booking.Status.CONFIRMED:
                raise PermissionDenied('Only confirmed bookings may be checked in.')
            booking.status = Booking.Status.CHECKED_IN
            booking.checked_in_at = timezone.now()
            booking.save(update_fields=['status', 'checked_in_at'])
            log_activity(request.user, "Passenger checked in", booking.booking_reference)
            log_activity(booking.passenger, f"Check-in {booking.booking_reference}", booking.flight.flight_number)
        elif action == 'checkout':
            if booking.status != Booking.Status.CHECKED_IN:
                raise PermissionDenied('Only checked-in passengers may be marked as travelled.')
            booking.status = Booking.Status.CHECKED_OUT
            booking.checked_out_at = timezone.now()
            booking.save(update_fields=['status', 'checked_out_at'])
            from simulation.completion import record_booking_fulfilled
            record_booking_fulfilled(booking, actor=request.user,
                task_assignment_id=request.session.get('active_simulation_task_assignment'))
            log_activity(request.user, "Passenger travelled", booking.booking_reference)
            log_activity(booking.passenger, f"Travel completed {booking.booking_reference}",
                         booking.flight.flight_number)
        elif action == 'modify':
            new_count = int(request.POST.get('passengers') or booking.passengers_count)
            current = booking.seat_entries.count()
            flight = booking.flight
            new_trip_type = request.POST.get('trip_type') or booking.trip_type
            if new_trip_type not in (Booking.TripType.ONE_WAY, Booking.TripType.ROUND_TRIP):
                new_trip_type = Booking.TripType.ONE_WAY
            new_return = _parse_date(request.POST.get('return_date'))
            if new_trip_type == Booking.TripType.ROUND_TRIP and not new_return:
                messages.error(request, 'Return date is required for a Round-Trip booking.')
            elif new_return and new_return <= flight.departure_time.date():
                messages.error(request, 'Return date must be after the departure date.')
            elif 0 <= new_count <= flight.capacity:
                if new_count > current:
                    default_name = booking.primary_guest_name or request.user.get_full_name() or ''
                    for _ in range(new_count - current):
                        Booking.BookingSeat.objects.create(booking=booking, passenger_name=default_name)
                elif new_count < current:
                    for seat in booking.seat_entries.all()[new_count:]:
                        seat.delete()
                booking.trip_type = new_trip_type
                booking.return_date = new_return if new_trip_type == Booking.TripType.ROUND_TRIP else None
                booking.special_requests = request.POST.get('special_requests', booking.special_requests)
                booking.travel_document_type = request.POST.get('travel_document_type', booking.travel_document_type)
                booking.travel_document_number = request.POST.get('travel_document_number', booking.travel_document_number)
                booking.payer_name = request.POST.get('payer_name', booking.payer_name)
                booking.payer_contact = request.POST.get('payer_contact', booking.payer_contact)
                booking.status = Booking.Status.MODIFIED
                booking.save()
                fare = booking.seat_entries.first().fare_class or Flight.FareClass.ECONOMY
                items = compute_airline_bill(
                    booking.flight, new_count, booking.flight.fare_for(fare),
                    services=booking.services.all(), baggage_charge=booking.extra_baggage,
                    baggage_kg=booking.extra_baggage_kg)
                if bill:
                    bill.calculate(items)
                    bill.save(update_fields=['items', 'total_amount'])
                booking.total_bill = bill.total_amount if bill else 0
                booking.balance_due = bill.balance_due if bill else 0
                booking.save(update_fields=['total_bill', 'balance_due'])
                log_activity(request.user, "Flight booking modified", booking.booking_reference)
                log_activity(booking.passenger, f"Flight {booking.booking_reference} modified",
                             f"Now {new_count} passenger(s)", )
                from simulation.completion import record_actor_task_event
                record_actor_task_event(
                    request.user, 'PASSENGER_BOOKING_MANAGED',
                    task_assignment_id=request.session.get(
                        'active_simulation_task_assignment'),
                    booking_reference=booking.booking_reference,
                )
            else:
                messages.error(request, f"Invalid passenger count (max {flight.capacity}).")
        elif action == 'cancel':
            from .services import AirlineWorkflowError

            try:
                request_cancellation_refund(
                    booking, request.user, reason=remark)
            except AirlineWorkflowError as exc:
                messages.error(request, str(exc))
            else:
                messages.success(
                    request,
                    'Cancellation request submitted. The Airline Billing Officer will review it.')
            return redirect('airlines:booking_detail', booking.id)
        elif action == 'pay':
            record_payment(
                customer=request.user if request.user == booking.passenger else booking.passenger,
                amount=request.POST.get('amount') or 0,
                method=request.POST.get('payment_method', 'GCASH'),
                service='flight',
                bill=bill,
            )
            booking.refresh_from_db()
            if bill:
                bill.refresh_from_db()
            booking.amount_paid = bill.amount_paid if bill else booking.amount_paid
            booking.balance_due = bill.balance_due if bill else 0
            booking.save(update_fields=['amount_paid', 'balance_due'])
        messages.success(request, "Action completed.")
        return redirect('airlines:booking_detail', booking.id)

    # A connecting booking has one `flight` (the first leg) but several segments,
    # so the page needs the whole chain and the tightest leg's capacity rather
    # than whichever leg happens to be on the row.  The rows are assembled here
    # rather than in the template so the seat chips line up with their leg and
    # the layover sits between the two legs it belongs to.
    itinerary = booking.itinerary
    legs = itinerary.ordered_legs if itinerary is not None else []
    timing = itinerary_timing(legs) if legs else None
    seats_by_segment = {}
    for seat in booking.seat_entries.filter(flight__isnull=False):
        seats_by_segment.setdefault(seat.segment_order, []).append(
            f"{seat.seat_number or '—'} {seat.get_fare_class_display()}")
    layovers = (timing or {}).get('layovers') or []
    itinerary_rows = []
    for index, leg in enumerate(legs):
        itinerary_rows.append({
            'leg': leg,
            'entry': timing['legs'][index] if timing and index < len(timing['legs']) else None,
            'layover': layovers[index] if index < len(layovers) else None,
            'seats': seats_by_segment.get(index + 1, []),
        })
    return render(request, 'airlines/booking_detail.html', {
        'booking': booking,
        'bill': bill,
        'payments': payments,
        'can_manage': can_manage,
        'ticketing_restricted': ticketing_restricted,
        'reservation_agent_restricted': reservation_agent_restricted,
        'can_mark_travelled': can_mark_travelled,
        'is_reservation_officer': reservation_agent_restricted,
        'can_print_ticket': can_print_ticket,
        'can_request_cancellation': can_request_cancellation,
        'cancellation': cancellation,
        'latest_cancellation': latest_cancellation,
        'pending_cancellation': pending_cancellation,
        'flight_capacity': booking.flight.capacity,
        'itinerary': itinerary,
        'itinerary_legs': legs,
        'itinerary_rows': itinerary_rows,
        'itinerary_timing': timing,
        'itinerary_capacity': min((leg.capacity for leg in legs), default=0),
    })


def _get_ticket_booking(request, booking_id):
    """Load a passenger-owned ticket only for guest/passenger accounts."""

    booking = get_object_or_404(
        Booking.objects.select_related('passenger', 'flight__airline', 'flight__aircraft'),
        pk=booking_id)
    if not _can_print_airline_ticket(request.user, booking):
        messages.warning(request, 'Ticket printing is available to guests and passengers only.')
        return None
    return booking


def _can_print_airline_ticket(user, booking):
    """Only a booking's guest/passenger may access its printable ticket."""
    from accounts.roles import (
        AIRLINE_STAFF_ROLE_KEYS, can_access_module, effective_role_keys)

    if not user or not user.is_authenticated or booking.passenger_id != user.pk:
        return False
    guest_passenger_roles = {
        'STUDENT', 'PASSENGER_AIRLINE', 'GUEST_HOTEL', 'CUSTOMER_TOUR',
        'RESORT_GUEST', 'RESTAURANT_GUEST', 'STAYCATION_GUEST',
        'LANDMARK_GUEST', 'TOUR_GUEST', 'PASSENGER_TRANSPORT', 'ACTIVITY_GUEST',
    }
    role_keys = effective_role_keys(user)
    return (
        bool(role_keys & guest_passenger_roles)
        and not bool(role_keys & AIRLINE_STAFF_ROLE_KEYS)
        and not can_access_module(user, 'airlines')
    )


@login_required
def ticket_detail(request, booking_id):
    from .ticket import build_ticket_context

    import base64

    booking = _get_ticket_booking(request, booking_id)
    if booking is None:
        return redirect('airlines:list')

    ctx = build_ticket_context(booking)
    ctx['qr']['data_uri'] = 'data:image/png;base64,' + base64.b64encode(ctx['qr']['png']).decode('ascii')
    return render(request, 'airlines/ticket_itinerary.html', {
        'ticket': ctx,
        'printable': booking.status in ('CONFIRMED', 'CHECKED_IN', 'COMPLETED', 'MODIFIED'),
    })


@login_required
def ticket_pdf(request, booking_id):
    from io import BytesIO

    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate

    from django.http import HttpResponse

    from .ticket import build_ticket_context
    from .ticket_pdf_itinerary import _build as build_pdf_story

    booking = _get_ticket_booking(request, booking_id)
    if booking is None:
        return redirect('airlines:list')

    ctx = build_ticket_context(booking)
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=landscape(A4),
        leftMargin=14 * mm, rightMargin=14 * mm,
        topMargin=9 * mm, bottomMargin=10 * mm,
        title=f"ATRUE E-Ticket Itinerary {booking.booking_reference}",
        author='ATRUE Travel & Tours (Simulation)',
    )
    story, on_page = build_pdf_story(ctx)
    doc.build(story, onFirstPage=on_page, onLaterPages=on_page)
    pdf = buffer.getvalue()
    buffer.close()

    response = HttpResponse(pdf, content_type='application/pdf')
    response['Content-Disposition'] = f"attachment; filename={ctx['download_name']}"
    return response
