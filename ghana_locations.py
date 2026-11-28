"""Ghana administrative regions and their major towns.

Used by vendor order-coverage settings and buyer delivery-location pickers.
Town lists are curated to the main commercial towns per region rather than
every settlement, which keeps the pickers usable on a phone.
"""

GHANA_REGIONS = {
    "Ahafo": [
        "Goaso", "Bechem", "Duayaw Nkwanta", "Hwidiem", "Kenyasi",
        "Mim", "Ntotroso", "Techimantia", "Acherensua", "Kukuom",
    ],
    "Ashanti": [
        "Kumasi", "Obuasi", "Ejisu", "Mampong", "Konongo", "Bekwai",
        "Agogo", "Offinso", "Tepa", "Mankranso", "Juaso", "Effiduase",
        "Asokwa", "Suame", "Tafo", "Barekese", "Abuakwa", "Nkawie",
    ],
    "Bono": [
        "Sunyani", "Berekum", "Dormaa Ahenkro", "Wenchi", "Techiman",
        "Nsoatre", "Japekrom", "Sampa", "Drobo", "Seikwa", "Nsawkaw",
    ],
    "Bono East": [
        "Techiman", "Kintampo", "Atebubu", "Yeji", "Kwame Danso",
        "Nkoranza", "Jema", "Busunya", "Prang", "Kajaji",
    ],
    "Central": [
        "Cape Coast", "Kasoa", "Winneba", "Mankessim", "Swedru",
        "Saltpond", "Elmina", "Dunkwa-on-Offin", "Twifo Praso",
        "Apam", "Agona Swedru", "Breman Asikuma", "Ajumako", "Abura",
    ],
    "Eastern": [
        "Koforidua", "Nkawkaw", "Suhum", "Akosombo", "Kade", "Asamankese",
        "Aburi", "Nsawam", "Somanya", "Odumase Krobo", "Begoro", "Donkorkrom",
        "Akim Oda", "Akim Swedru", "Mpraeso", "Atimpoku",
    ],
    "Greater Accra": [
        "Accra", "Tema", "Madina", "Adenta", "Teshie", "Nungua", "Ashaiman",
        "Kasoa", "Dodowa", "Amasaman", "Kpone", "Prampram", "Ada Foah",
        "Weija", "Dansoman", "Spintex", "East Legon", "Ablekuma",
    ],
    "North East": [
        "Nalerigu", "Gambaga", "Walewale", "Bunkpurugu", "Yunyoo",
        "Chereponi", "Saboba", "Nakpanduri", "Binde",
    ],
    "Northern": [
        "Tamale", "Yendi", "Savelugu", "Tolon", "Kumbungu", "Gushegu",
        "Karaga", "Bimbilla", "Wulensi", "Zabzugu", "Tatale", "Sang",
    ],
    "Oti": [
        "Dambai", "Jasikan", "Kadjebi", "Nkwanta", "Kete Krachi",
        "Chinderi", "Worawora", "Brewaniase", "Kpassa",
    ],
    "Savannah": [
        "Damongo", "Salaga", "Bole", "Sawla", "Daboya", "Buipe",
        "Yapei", "Larabanga", "Tuna", "Kalba",
    ],
    "Upper East": [
        "Bolgatanga", "Bawku", "Navrongo", "Zebilla", "Paga", "Sandema",
        "Garu", "Tempane", "Bongo", "Chiana", "Sirigu",
    ],
    "Upper West": [
        "Wa", "Lawra", "Nandom", "Tumu", "Jirapa", "Nadowli",
        "Gwollu", "Funsi", "Wechiau", "Hamile",
    ],
    "Volta": [
        "Ho", "Hohoe", "Aflao", "Keta", "Akatsi", "Sogakope", "Anloga",
        "Kpando", "Dzodze", "Peki", "Adidome", "Battor", "Kpeve", "Ve Golokwati",
    ],
    "Western": [
        "Sekondi-Takoradi", "Tarkwa", "Axim", "Shama", "Prestea",
        "Bogoso", "Agona Nkwanta", "Elubo", "Half Assini", "Daboase",
        "Mpohor", "Aboso",
    ],
    "Western North": [
        "Sefwi Wiawso", "Bibiani", "Enchi", "Juaboso", "Sefwi Bekwai",
        "Awaso", "Akontombra", "Bodi", "Dadieso", "Essam",
    ],
}

REGION_NAMES = list(GHANA_REGIONS.keys())


def towns_for(region):
    """Return the town list for a region, or an empty list if unknown."""
    return GHANA_REGIONS.get(region, [])


def all_towns():
    """Flat list of every town across all regions."""
    return [town for towns in GHANA_REGIONS.values() for town in towns]


def normalise(value):
    """Lowercase and strip a place name for tolerant comparison."""
    return " ".join(str(value or "").strip().lower().split())


def town_in_region(town, region):
    """True when the town belongs to the given region."""
    target = normalise(town)
    return any(normalise(t) == target for t in towns_for(region))


def region_of_town(town):
    """Return the region containing the town, or None."""
    target = normalise(town)
    for region, towns in GHANA_REGIONS.items():
        if any(normalise(t) == target for t in towns):
            return region
    return None
