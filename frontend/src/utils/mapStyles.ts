import type { StyleSpecification } from 'maplibre-gl';

export type MapLayerKey =
  | 'kartverket_topo'
  | 'kartverket_turkart'
  | 'kartverket_graatone'
  | 'carto_voyager'
  | 'opentopomap'
  | 'satellite'
  | 'satellite_hybrid';

export const MAP_LAYERS: Record<
  MapLayerKey,
  { tiles: string[]; overlayTiles?: string[]; attribution: string; maxzoom: number; shadedRelief?: boolean }
> = {
  kartverket_topo: {
    tiles: ['https://cache.kartverket.no/v1/wmts/1.0.0/topo/default/webmercator/{z}/{y}/{x}.png'],
    attribution: '© Kartverket',
    maxzoom: 18,
    shadedRelief: true,
  },
  kartverket_turkart: {
    tiles: ['https://cache.kartverket.no/v1/wmts/1.0.0/toporaster/default/webmercator/{z}/{y}/{x}.png'],
    attribution: '© Kartverket',
    maxzoom: 18,
    shadedRelief: true,
  },
  kartverket_graatone: {
    tiles: ['https://cache.kartverket.no/v1/wmts/1.0.0/topograatone/default/webmercator/{z}/{y}/{x}.png'],
    attribution: '© Kartverket',
    maxzoom: 18,
  },
  carto_voyager: {
    tiles: ['https://basemaps.cartocdn.com/rastertiles/voyager/{z}/{x}/{y}.png'],
    attribution: '© OpenStreetMap, © CARTO',
    maxzoom: 19,
  },
  opentopomap: {
    tiles: ['https://tile.opentopomap.org/{z}/{x}/{y}.png'],
    attribution: '© OpenStreetMap, © OpenTopoMap',
    maxzoom: 17,
    shadedRelief: true,
  },
  satellite: {
    tiles: ['https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}'],
    attribution: '© Esri, Maxar, Earthstar Geographics',
    maxzoom: 19,
  },
  satellite_hybrid: {
    tiles: ['https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}'],
    overlayTiles: [
      'https://services.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}',
    ],
    attribution: '© Esri, Maxar, Earthstar Geographics',
    maxzoom: 19,
  },
};

export function buildMapStyle(layerKey: MapLayerKey, enable3D: boolean): StyleSpecification {
  const layer = MAP_LAYERS[layerKey];
  const useHillshade = enable3D && !layer.shadedRelief;
  const sources: StyleSpecification['sources'] = {
    basemap: {
      type: 'raster',
      tiles: layer.tiles,
      tileSize: 256,
      maxzoom: layer.maxzoom,
      attribution: layer.attribution,
    },
    ...(enable3D
      ? {
          terrainDem: {
            type: 'raster-dem' as const,
            tiles: ['https://tiles.mapterhorn.com/{z}/{x}/{y}.webp'],
            tileSize: 512,
            encoding: 'terrarium' as const,
            maxzoom: 14,
            attribution: '© Mapterhorn DEM',
          },
        }
      : {}),
  };

  if (layer.overlayTiles) {
    sources.overlay = {
      type: 'raster',
      tiles: layer.overlayTiles,
      tileSize: 256,
      maxzoom: layer.maxzoom,
    };
  }

  return {
    version: 8,
    sources,
    layers: [
      {
        id: 'basemap-layer',
        type: 'raster',
        source: 'basemap',
      },
      ...(layer.overlayTiles
        ? [
            {
              id: 'overlay-layer',
              type: 'raster' as const,
              source: 'overlay',
            },
          ]
        : []),
      ...(useHillshade
        ? [
            {
              id: 'hillshade-layer',
              type: 'hillshade' as const,
              source: 'terrainDem',
              paint: {
                'hillshade-exaggeration': layerKey.startsWith('satellite') ? 0.15 : 0.22,
              },
            },
          ]
        : []),
    ],
    ...(enable3D
      ? {
          terrain: {
            source: 'terrainDem',
            exaggeration: 1.25,
          },
        }
      : {}),
  };
}
