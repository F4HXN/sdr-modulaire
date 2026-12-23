# Dans le conteneur : bibliothèque réduite aux deux fonctions utilisées par le module.
set -e
export PATH=/cmake/bin:$PATH
cp -r /src /b; cp -r /pffft /b/pffft; mkdir /b/b; cd /b/b
cmake .. -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF -DCMAKE_POSITION_INDEPENDENT_CODE=ON \
  -DFETCHCONTENT_SOURCE_DIR_MBELIB_PFFFT=/b/pffft -DMBELIB_BUILD_TESTS=OFF -DMBELIB_BUILD_EXAMPLES=OFF \
  -DMBELIB_WARNINGS_AS_ERRORS=OFF -DCMAKE_C_FLAGS="-ffunction-sections -fdata-sections" >/tmp/c 2>&1 || { tail -20 /tmp/c; exit 1; }
make mbe-static -j4 >/tmp/m 2>&1 || { tail -20 /tmp/m; exit 1; }
printf '{ global: mbe_initMbeParms; mbe_processAmbe3600x2450SoftFramef; local: *; };' > /tmp/v
gcc -shared -fPIC -O2 -s -o /out/libmbe-neo.so -Wl,--version-script=/tmp/v -Wl,--gc-sections -Wl,-u,mbe_initMbeParms \
  -Wl,-u,mbe_processAmbe3600x2450SoftFramef "$(find . -name 'libmbe-neo*.a' | head -1)" -lm
chown "$1" /out/libmbe-neo.so
