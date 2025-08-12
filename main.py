#!/usr/bin/env python3
"""
OSM MCP Server - OpenStreetMap data access via Model Context Protocol
Provides geocoding, reverse geocoding, and OSM vector data retrieval
"""

import asyncio
import json
import logging
from typing import Any, Dict, List, Optional, Union
from urllib.parse import quote_plus, urlencode
import aiohttp
from mcp.server import Server
from mcp.types import Tool, TextContent
import mcp.server.stdio

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Configuration
NOMINATIM_BASE_URL = "https://nominatim.openstreetmap.org"
OVERPASS_BASE_URL = "https://overpass-api.de/api/interpreter"
REQUEST_TIMEOUT = 30
USER_AGENT = "OSM-MCP/1.0"

class OSMError(Exception):
    """Custom exception for OSM-related errors"""
    def __init__(self, error_type: str, message: str, details: Optional[Dict] = None):
        self.error_type = error_type
        self.message = message
        self.details = details or {}
        super().__init__(message)

class OSMMCPServer:
    """MCP Server for OSM data access"""
    
    def __init__(self):
        self.session: Optional[aiohttp.ClientSession] = None
    
    async def _get_session(self) -> aiohttp.ClientSession:
        """Get or create HTTP session"""
        if self.session is None:
            timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
            headers = {"User-Agent": USER_AGENT}
            self.session = aiohttp.ClientSession(timeout=timeout, headers=headers)
        return self.session
    
    async def _make_request(self, url: str, params: Optional[Dict] = None) -> Dict:
        """Make HTTP request with error handling"""
        session = await self._get_session()
        try:
            async with session.get(url, params=params) as response:
                if response.status != 200:
                    raise OSMError(
                        "api_error",
                        f"HTTP {response.status}: {response.reason}",
                        {"url": url, "status": response.status}
                    )
                return await response.json()
        except asyncio.TimeoutError:
            raise OSMError(
                "timeout",
                f"Request timed out after {REQUEST_TIMEOUT} seconds",
                {"url": url}
            )
        except aiohttp.ClientError as e:
            raise OSMError(
                "network_error",
                f"Network error: {str(e)}",
                {"url": url}
            )
    
    async def _post_request(self, url: str, data: str) -> Dict:
        """Make HTTP POST request with error handling"""
        session = await self._get_session()
        try:
            async with session.post(url, data=data) as response:
                if response.status != 200:
                    raise OSMError(
                        "api_error",
                        f"HTTP {response.status}: {response.reason}",
                        {"url": url, "status": response.status}
                    )
                return await response.json()
        except asyncio.TimeoutError:
            raise OSMError(
                "timeout",
                f"Request timed out after {REQUEST_TIMEOUT} seconds",
                {"url": url}
            )
        except aiohttp.ClientError as e:
            raise OSMError(
                "network_error",
                f"Network error: {str(e)}",
                {"url": url}
            )
    
    async def geocode(self, query: str, limit: int = 5) -> Dict:
        """Geocode address or place name to coordinates"""
        params = {
            "q": query,
            "format": "json",
            "addressdetails": "0",
            "limit": str(limit)
        }
        
        url = f"{NOMINATIM_BASE_URL}/search"
        data = await self._make_request(url, params)
        
        if not data:
            raise OSMError(
                "not_found",
                f"No results found for query: {query}",
                {"query": query}
            )
        
        results = []
        for item in data:
            results.append({
                "name": item.get("display_name", ""),
                "lat": float(item["lat"]),
                "lon": float(item["lon"]),
                "type": item.get("type", "unknown"),
                "importance": float(item.get("importance", 0))
            })
        
        return {"results": results}
    
    async def reverse_geocode(self, lat: float, lon: float, zoom: int = 18) -> Dict:
        """Find place name from coordinates"""
        params = {
            "lat": str(lat),
            "lon": str(lon),
            "format": "json",
            "zoom": str(zoom),
            "addressdetails": "0"
        }
        
        url = f"{NOMINATIM_BASE_URL}/reverse"
        data = await self._make_request(url, params)
        
        if "error" in data:
            raise OSMError(
                "not_found",
                f"No results found for coordinates: {lat}, {lon}",
                {"lat": lat, "lon": lon}
            )
        
        return {
            "name": data.get("display_name", ""),
            "lat": float(data["lat"]),
            "lon": float(data["lon"]),
            "type": data.get("type", "unknown")
        }
    
    def _build_overpass_query(self, area: Dict, filters: List[Dict], 
                             element_types: List[str], limit: int) -> str:
        """Build Overpass QL query"""
        query_parts = ["[out:json][timeout:25];", "("]
        
        # Handle different area types
        if area["type"] == "bbox":
            bbox = f"({area['south']},{area['west']},{area['north']},{area['east']})"
        elif area["type"] == "place":
            query_parts.insert(1, f'area["name"="{area["name"]}"]->.searchArea;')
            bbox = "(area.searchArea)"
        elif area["type"] == "around":
            bbox = f"(around:{area['radius']},{area['lat']},{area['lon']})"
        else:
            raise OSMError("invalid_params", f"Unknown area type: {area['type']}")
        
        # Build filter conditions
        filter_conditions = []
        for f in filters:
            if "value" in f:
                if "contains" in f:
                    filter_conditions.append(f'["{f["key"]}"~"{f["contains"]}",i]')
                else:
                    filter_conditions.append(f'["{f["key"]}"="{f["value"]}"]')
            else:
                filter_conditions.append(f'["{f["key"]}"]')
        
        filter_str = "".join(filter_conditions)
        
        # Add element type queries
        for element_type in element_types:
            query_parts.append(f"  {element_type}{filter_str}{bbox};")
        
        query_parts.extend([");", f"out geom {limit};"])
        
        return "\n".join(query_parts)
    
    def _osm_to_geojson(self, osm_data: Dict) -> Dict:
        """Convert OSM data to GeoJSON"""
        features = []
        
        for element in osm_data.get("elements", []):
            properties = element.get("tags", {})
            geometry = None
            
            if element["type"] == "node":
                geometry = {
                    "type": "Point",
                    "coordinates": [element["lon"], element["lat"]]
                }
            elif element["type"] == "way":
                if "geometry" in element:
                    coords = [[node["lon"], node["lat"]] for node in element["geometry"]]
                    # Check if it's a closed polygon
                    if len(coords) > 3 and coords[0] == coords[-1]:
                        geometry = {
                            "type": "Polygon",
                            "coordinates": [coords]
                        }
                    else:
                        geometry = {
                            "type": "LineString",
                            "coordinates": coords
                        }
            elif element["type"] == "relation":
                # For relations, we'll just use the first member's geometry as a simplified approach
                # In a full implementation, you'd want to handle multipolygons properly
                if "members" in element:
                    # This is simplified - in reality, relations are complex
                    continue
            
            if geometry:
                features.append({
                    "type": "Feature",
                    "properties": properties,
                    "geometry": geometry
                })
        
        return {
            "type": "FeatureCollection",
            "features": features
        }
    
    async def query_osm(self, area: Dict, filters: List[Dict], 
                       element_types: List[str] = None, limit: int = 100) -> Dict:
        """Query OSM for vector data"""
        if element_types is None:
            element_types = ["node", "way", "relation"]
        
        # Validate area
        if area["type"] not in ["bbox", "place", "around"]:
            raise OSMError("invalid_params", f"Invalid area type: {area['type']}")
        
        # Build and execute Overpass query
        query = self._build_overpass_query(area, filters, element_types, limit)
        
        try:
            osm_data = await self._post_request(OVERPASS_BASE_URL, query)
        except OSMError as e:
            if e.error_type == "api_error" and "429" in str(e.details.get("status", "")):
                raise OSMError(
                    "rate_limit",
                    "Rate limit exceeded. Please wait before making another request.",
                    {"query": query}
                )
            raise
        
        # Check for Overpass API errors
        if "remark" in osm_data:
            raise OSMError(
                "api_error",
                f"Overpass API error: {osm_data['remark']}",
                {"query": query}
            )
        
        # Convert to GeoJSON
        geojson = self._osm_to_geojson(osm_data)
        
        if not geojson["features"]:
            raise OSMError(
                "not_found",
                "No features found matching the query criteria",
                {"query": query}
            )
        
        return geojson
    
    async def cleanup(self):
        """Cleanup resources"""
        if self.session:
            await self.session.close()
            self.session = None

# Initialize server
app = Server("osm-mcp")
osm_server = OSMMCPServer()

@app.list_tools()
async def list_tools() -> List[Tool]:
    """List available tools"""
    return [
        Tool(
            name="geocode",
            description="Convert address or place name to geographic coordinates",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Address or place name to geocode"
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of results (default: 5)",
                        "default": 5,
                        "minimum": 1,
                        "maximum": 20
                    }
                },
                "required": ["query"]
            }
        ),
        Tool(
            name="reverse_geocode",
            description="Find place name from geographic coordinates",
            inputSchema={
                "type": "object",
                "properties": {
                    "lat": {
                        "type": "number",
                        "description": "Latitude coordinate"
                    },
                    "lon": {
                        "type": "number",
                        "description": "Longitude coordinate"
                    },
                    "zoom": {
                        "type": "integer",
                        "description": "Detail level: 3=country, 10=city, 18=building (default: 18)",
                        "default": 18,
                        "minimum": 3,
                        "maximum": 18
                    }
                },
                "required": ["lat", "lon"]
            }
        ),
        Tool(
            name="query_osm",
            description="Retrieve OSM vector data within a specified area",
            inputSchema={
                "type": "object",
                "properties": {
                    "area": {
                        "type": "object",
                        "description": "Area definition",
                        "oneOf": [
                            {
                                "type": "object",
                                "properties": {
                                    "type": {"const": "bbox"},
                                    "south": {"type": "number"},
                                    "west": {"type": "number"},
                                    "north": {"type": "number"},
                                    "east": {"type": "number"}
                                },
                                "required": ["type", "south", "west", "north", "east"]
                            },
                            {
                                "type": "object",
                                "properties": {
                                    "type": {"const": "place"},
                                    "name": {"type": "string"}
                                },
                                "required": ["type", "name"]
                            },
                            {
                                "type": "object",
                                "properties": {
                                    "type": {"const": "around"},
                                    "lat": {"type": "number"},
                                    "lon": {"type": "number"},
                                    "radius": {"type": "number"}
                                },
                                "required": ["type", "lat", "lon", "radius"]
                            }
                        ]
                    },
                    "filters": {
                        "type": "array",
                        "description": "OSM tag filters",
                        "items": {
                            "type": "object",
                            "properties": {
                                "key": {"type": "string"},
                                "value": {"type": "string"},
                                "contains": {"type": "string"}
                            },
                            "required": ["key"]
                        }
                    },
                    "element_types": {
                        "type": "array",
                        "description": "OSM element types to include (default: all)",
                        "items": {
                            "type": "string",
                            "enum": ["node", "way", "relation"]
                        },
                        "default": ["node", "way", "relation"]
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of results (default: 100)",
                        "default": 100,
                        "minimum": 1,
                        "maximum": 1000
                    }
                },
                "required": ["area", "filters"]
            }
        )
    ]

@app.call_tool()
async def call_tool(name: str, arguments: Dict[str, Any]) -> List[TextContent]:
    """Handle tool calls"""
    try:
        if name == "geocode":
            result = await osm_server.geocode(
                query=arguments["query"],
                limit=arguments.get("limit", 5)
            )
        elif name == "reverse_geocode":
            result = await osm_server.reverse_geocode(
                lat=arguments["lat"],
                lon=arguments["lon"],
                zoom=arguments.get("zoom", 18)
            )
        elif name == "query_osm":
            result = await osm_server.query_osm(
                area=arguments["area"],
                filters=arguments["filters"],
                element_types=arguments.get("element_types", ["node", "way", "relation"]),
                limit=arguments.get("limit", 100)
            )
        else:
            raise OSMError("invalid_params", f"Unknown tool: {name}")
        
        return [TextContent(type="text", text=json.dumps(result, indent=2))]
    
    except OSMError as e:
        error_response = {
            "error": e.error_type,
            "message": e.message,
            "details": e.details
        }
        return [TextContent(type="text", text=json.dumps(error_response, indent=2))]
    except Exception as e:
        logger.exception(f"Unexpected error in tool {name}")
        error_response = {
            "error": "internal_error",
            "message": f"Internal error: {str(e)}",
            "details": {"tool": name, "arguments": arguments}
        }
        return [TextContent(type="text", text=json.dumps(error_response, indent=2))]

async def main():
    """Main entry point"""
    try:
        async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
            await app.run(read_stream, write_stream, app.create_initialization_options())
    finally:
        await osm_server.cleanup()

if __name__ == "__main__":
    asyncio.run(main())